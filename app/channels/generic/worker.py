"""连接型渠道的常驻进程。

    python -m app.channels.generic.worker

只托管 `capabilities.webhook == False` 的渠道（当前是企业微信机器人）。
webhook 型渠道由 FastAPI 路由直接处理，不需要这个进程。

职责：

- 每 `GENERIC_CHANNEL_WORKER_POLL_SECONDS` 扫一次库，按 `is_enabled` 与
  `config_fingerprint` 对齐「应该连哪些渠道」；
- 配置指纹变化 → 断开旧连接、按新凭据重连；
- 每轮给在跑的渠道写 `worker_heartbeat_at`，面板据此判 offline；
- 连接失败/断开由连接体上报状态，这里只落库。

单实例假设与钉钉/飞书 worker 一致：同一个渠道被两个进程同时托管会互相挤掉连接。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import func, select, update

from app.channels.generic import registry
from app.core.config import settings
from app.db.session import SessionLocal
from app.models.app_channel import (
    STATUS_CONNECTED,
    STATUS_CONNECTING,
    STATUS_ERROR,
    WfAppChannel,
)
from app.services import app_channel_service as channel_service

log = logging.getLogger(__name__)


@dataclass
class _Running:
    channel_type: str
    fingerprint: str
    connector: Any
    task: asyncio.Task


class ChannelSupervisor:
    def __init__(self) -> None:
        self._running: dict[int, _Running] = {}

    async def run(self) -> None:
        poll = float(getattr(settings, "GENERIC_CHANNEL_WORKER_POLL_SECONDS", 15.0) or 15.0)
        while True:
            try:
                await self.reconcile()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 单轮失败不能让进程退出
                log.exception("渠道 worker 同步失败")
            await asyncio.sleep(max(1.0, poll))

    async def shutdown(self) -> None:
        for channel_id in list(self._running):
            await self._stop(channel_id)

    async def reconcile(self) -> None:
        with SessionLocal() as db:  # type: ignore[call-arg]
            rows = list(
                db.scalars(
                    select(WfAppChannel).where(WfAppChannel.is_enabled.is_(True))
                ).all()
            )
            db.expunge_all()

        wanted: dict[int, tuple[Any, str]] = {}
        for channel in rows:
            adapter = registry.get_adapter(channel.channel_type)
            if adapter is None or adapter.capabilities.webhook:
                continue
            wanted[int(channel.id)] = (channel, channel.config_fingerprint)

        for channel_id in list(self._running):
            if channel_id not in wanted or self._running[channel_id].fingerprint != wanted[channel_id][1]:
                log.info("渠道 #%s 配置变更或已停用，断开连接", channel_id)
                await self._stop(channel_id)

        for channel_id, (channel, fingerprint) in wanted.items():
            if channel_id not in self._running:
                self._start(channel, fingerprint)

        self._heartbeat(list(self._running))

    def _start(self, channel: WfAppChannel, fingerprint: str) -> None:
        adapter = registry.get_adapter(channel.channel_type)
        if adapter is None:
            return
        try:
            config = channel_service.load_config(channel)
        except HTTPException as exc:
            self._set_status(int(channel.id), STATUS_ERROR, str(exc.detail))
            return

        connector = adapter.create_connector(
            channel,
            config,
            on_message=self._on_message,
            on_status=self._on_status,
        )
        task = asyncio.create_task(
            connector.run(), name=f"channel-{channel.channel_type}-{channel.id}"
        )
        self._running[int(channel.id)] = _Running(
            channel_type=channel.channel_type,
            fingerprint=fingerprint,
            connector=connector,
            task=task,
        )
        self._set_status(int(channel.id), STATUS_CONNECTING, None)
        task.add_done_callback(
            lambda done, cid=int(channel.id): self._on_task_done(cid, done)
        )

    async def _stop(self, channel_id: int) -> None:
        entry = self._running.pop(int(channel_id), None)
        if entry is None:
            return
        try:
            await asyncio.wait_for(entry.connector.stop(), timeout=10)
        except Exception:  # noqa: BLE001 - 关闭失败也要继续清理
            log.warning("渠道 #%s 关闭连接超时/失败", channel_id)
        entry.task.cancel()
        await asyncio.gather(entry.task, return_exceptions=True)
        adapter = registry.get_adapter(entry.channel_type)
        detach = getattr(adapter, "detach", None)
        if callable(detach):
            detach(int(channel_id))

    def _on_task_done(self, channel_id: int, task: asyncio.Task) -> None:
        entry = self._running.get(int(channel_id))
        if entry is not None and entry.task is task:
            # 连接体自行退出（不可恢复）：摘掉，下一轮按配置重新拉起。
            self._running.pop(int(channel_id), None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("渠道 #%s 连接任务异常退出：%s", channel_id, exc, exc_info=exc)
            self._set_status(int(channel_id), STATUS_ERROR, str(exc))

    async def _on_message(self, channel_id: int, inbound) -> None:
        try:
            await channel_service.handle_connection_message(int(channel_id), inbound)
        except Exception:  # noqa: BLE001 - 单条消息失败不能拖垮连接
            log.exception("渠道 #%s 处理消息失败", channel_id)

    async def _on_status(self, channel_id: int, status: str, error: Optional[str]) -> None:
        self._set_status(int(channel_id), status, error)

    def _set_status(self, channel_id: int, status: str, error: Optional[str]) -> None:
        try:
            with SessionLocal() as db:  # type: ignore[call-arg]
                channel = db.get(WfAppChannel, int(channel_id))
                if channel is None:
                    return
                channel.status = status
                channel.last_error = error
                if status == STATUS_CONNECTED:
                    channel.last_connected_at = datetime.now()
                db.commit()
        except Exception:  # noqa: BLE001 - 状态写库失败不影响连接
            log.exception("渠道 #%s 状态落库失败", channel_id)

    def _heartbeat(self, channel_ids: list[int]) -> None:
        if not channel_ids:
            return
        try:
            with SessionLocal() as db:  # type: ignore[call-arg]
                db.execute(
                    update(WfAppChannel)
                    .where(WfAppChannel.id.in_(channel_ids))
                    .values(worker_heartbeat_at=func.now())
                )
                db.commit()
        except Exception:  # noqa: BLE001
            log.exception("渠道 worker 心跳写入失败")


async def _amain() -> None:
    supervisor = ChannelSupervisor()
    try:
        await supervisor.run()
    finally:
        await supervisor.shutdown()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    # 导入即注册内置适配器；worker 与 API 进程用的是同一份注册表。
    from app.channels.generic import adapters as _adapters  # noqa: F401

    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        log.info("渠道 worker 已停止")


if __name__ == "__main__":
    main()
