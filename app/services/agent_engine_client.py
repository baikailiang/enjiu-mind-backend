"""通用任务对 agent-engine 的最小客户端：探活 + SSE 解析。

文档问答里已有一份更复杂的代理逻辑（引用/降级）；通用任务不复用那套业务语义，
只共享这一层传输能力，避免两条链路互相牵制。
"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator

import httpx

from app.services.agent_engine_registry import AgentEngineTarget


def engine_headers(target: AgentEngineTarget) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if target.token:
        headers["X-Engine-Token"] = target.token
    return headers


async def engine_ready(target: AgentEngineTarget) -> bool:
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
            response = await client.get(f"{target.base_url.rstrip('/')}/healthz")
            return response.status_code == 200
    except Exception:  # noqa: BLE001
        return False


def make_client(target: AgentEngineTarget, *, timeout: float = 30.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=target.base_url.rstrip("/"),
        headers=engine_headers(target),
        timeout=httpx.Timeout(timeout, read=None),
        trust_env=False,
    )


async def iter_engine_events(
    client: httpx.AsyncClient,
    run_id: str,
    *,
    after: int = 0,
) -> AsyncIterator[tuple[int, str, dict[str, Any]]]:
    """解析引擎 SSE，返回 (seq, type, data)。心跳返回 (seq, "__ping__", {})。"""
    params = {"after": after} if after > 0 else None
    async with client.stream(
        "GET", f"/v1/runs/{run_id}/events", params=params, timeout=None
    ) as response:
        if response.status_code != 200:
            body = (await response.aread()).decode(errors="replace")
            raise RuntimeError(f"事件流 {response.status_code}: {body[:200]}")
        event_type = ""
        seq = after
        data_lines: list[str] = []
        iterator = response.aiter_lines().__aiter__()
        while True:
            try:
                line = await iterator.__anext__()
            except StopAsyncIteration:
                break
            if line.startswith(":"):
                yield seq, "__ping__", {}
                continue
            if line.startswith("id: "):
                try:
                    seq = int(line[4:].strip())
                except ValueError:
                    pass
            elif line.startswith("event: "):
                event_type = line[7:].strip()
            elif line.startswith("data: "):
                data_lines.append(line[6:])
            elif line == "":
                if data_lines:
                    try:
                        payload = json.loads("\n".join(data_lines))
                    except (TypeError, ValueError):
                        payload = {}
                    if isinstance(payload, dict):
                        seq = int(payload.get("seq") or seq)
                        event_type = str(payload.get("type") or event_type or "unknown")
                    yield seq, event_type or "unknown", payload if isinstance(payload, dict) else {}
                event_type = ""
                data_lines = []


def event_data(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


class EngineAdminError(Exception):
    """引擎管理接口错误：保留引擎错误码，转成用户可读文案。"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


def _raise_admin_error(response: httpx.Response) -> None:
    detail: Any = None
    try:
        detail = response.json().get("detail")
    except Exception:  # noqa: BLE001 - 非 JSON 错误体
        detail = response.text
    code = ""
    message = ""
    if isinstance(detail, dict):
        code = str(detail.get("code") or "")
        message = str(detail.get("message") or "")
    elif isinstance(detail, list) and detail:
        code = "validation"
        message = "引擎拒绝了请求参数"
    else:
        message = str(detail or "")
    raise EngineAdminError(
        response.status_code,
        code or f"engine_http_{response.status_code}",
        message or f"引擎返回 {response.status_code}",
    )


async def admin_info(target: AgentEngineTarget) -> dict[str, Any]:
    async with make_client(target, timeout=10.0) as client:
        response = await client.get("/v1/admin/info")
    if response.status_code != 200:
        _raise_admin_error(response)
    return response.json()


async def admin_plugin_install(
    target: AgentEngineTarget,
    *,
    name: str,
    version: str,
    source_type: str = "npm",
    source_url: str = "",
    source_commit: str = "",
    requested_by: str = "",
) -> dict[str, Any]:
    async with make_client(target, timeout=20.0) as client:
        response = await client.post(
            "/v1/admin/plugins/install",
            json={
                "name": name,
                "version": version,
                "source_type": source_type,
                "source_url": source_url,
                "source_commit": source_commit,
                "requested_by": requested_by,
            },
        )
    if response.status_code not in (200, 202):
        _raise_admin_error(response)
    return response.json()


async def admin_plugin_uninstall(
    target: AgentEngineTarget, *, name: str, requested_by: str = ""
) -> dict[str, Any]:
    async with make_client(target, timeout=20.0) as client:
        response = await client.post(
            "/v1/admin/plugins/uninstall",
            json={"name": name, "requested_by": requested_by},
        )
    if response.status_code not in (200, 202):
        _raise_admin_error(response)
    return response.json()


async def admin_job(target: AgentEngineTarget, job_id: str) -> dict[str, Any]:
    async with make_client(target, timeout=10.0) as client:
        response = await client.get(f"/v1/admin/jobs/{job_id}")
    if response.status_code != 200:
        _raise_admin_error(response)
    return response.json()
