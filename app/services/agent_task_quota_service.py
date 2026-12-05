"""通用任务配额：并发、每日运行、每日 token、每分钟创建。

准入在创建/重试任务前完成，按“用户 + 日期”行加锁，保证多 worker 下计数不丢。
0 表示不限；策略优先级：用户覆盖 > 租户默认 > 环境变量默认。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.agent_task import (
    TASK_STATUS_QUEUED,
    TASK_STATUS_RUNNING,
    AgentTask,
)
from app.models.agent_task_governance import (
    TENANT_DEFAULT_USER_ID,
    AgentTaskQuotaPolicy,
    AgentTaskUsageDaily,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class QuotaPolicy:
    max_concurrent_runs: int = 0
    runs_per_day: int = 0
    tokens_per_day: int = 0
    max_creates_per_minute: int = 0
    enabled: bool = True
    source: str = "env"


class AgentTaskQuotaExceeded(Exception):
    """配额拒绝；由端点转成 429。"""

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        limit: int = 0,
        used: int = 0,
        retry_after: int = 60,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.limit = limit
        self.used = used
        self.retry_after = max(1, int(retry_after))

    def headers(self) -> dict[str, str]:
        return {
            "Retry-After": str(self.retry_after),
            "X-Agent-Task-Quota-Reason": self.reason,
            "X-Agent-Task-Quota-Limit": str(self.limit),
            "X-Agent-Task-Quota-Used": str(self.used),
        }


def _env_policy() -> QuotaPolicy:
    return QuotaPolicy(
        max_concurrent_runs=max(
            0, int(settings.AGENT_TASK_QUOTA_MAX_CONCURRENT_RUNS or 0)
        ),
        runs_per_day=max(0, int(settings.AGENT_TASK_QUOTA_RUNS_PER_DAY or 0)),
        tokens_per_day=max(0, int(settings.AGENT_TASK_QUOTA_TOKENS_PER_DAY or 0)),
        max_creates_per_minute=max(
            0, int(settings.AGENT_TASK_QUOTA_CREATES_PER_MINUTE or 0)
        ),
        enabled=True,
        source="env",
    )


def _from_row(row: AgentTaskQuotaPolicy, source: str) -> QuotaPolicy:
    return QuotaPolicy(
        max_concurrent_runs=max(0, int(row.max_concurrent_runs or 0)),
        runs_per_day=max(0, int(row.runs_per_day or 0)),
        tokens_per_day=max(0, int(row.tokens_per_day or 0)),
        max_creates_per_minute=max(0, int(row.max_creates_per_minute or 0)),
        enabled=bool(row.enabled),
        source=source,
    )


def resolve_policy(db: Session, *, tenant_id: int, user_id: int) -> QuotaPolicy:
    rows = list(
        db.scalars(
            select(AgentTaskQuotaPolicy).where(
                AgentTaskQuotaPolicy.tenant_id == tenant_id,
                AgentTaskQuotaPolicy.user_id.in_((user_id, TENANT_DEFAULT_USER_ID)),
            )
        ).all()
    )
    user_row = (
        next((row for row in rows if row.user_id == user_id), None)
        if user_id != TENANT_DEFAULT_USER_ID
        else None
    )
    if user_row is not None:
        return _from_row(user_row, "user")
    tenant_row = next(
        (row for row in rows if row.user_id == TENANT_DEFAULT_USER_ID), None
    )
    if tenant_row is not None:
        return _from_row(tenant_row, "tenant")
    return _env_policy()


def _minute_epoch() -> int:
    return int(time.time() // 60)


def _seconds_until_tomorrow() -> int:
    now = datetime.now()
    tomorrow = datetime.combine(now.date() + timedelta(days=1), dt_time.min)
    return max(1, int((tomorrow - now).total_seconds()))


def _locked_usage_row(
    db: Session, *, tenant_id: int, user_id: int, usage_date: date
) -> AgentTaskUsageDaily:
    for _ in range(2):
        row = db.scalar(
            select(AgentTaskUsageDaily)
            .where(
                AgentTaskUsageDaily.tenant_id == tenant_id,
                AgentTaskUsageDaily.user_id == user_id,
                AgentTaskUsageDaily.usage_date == usage_date,
            )
            .with_for_update()
        )
        if row is not None:
            return row
        row = AgentTaskUsageDaily(
            tenant_id=tenant_id,
            user_id=user_id,
            usage_date=usage_date,
        )
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
            return row
        except IntegrityError:
            # 并发首建仅回滚保存点，保留调用方已有的事务和行锁。
            continue
    raise RuntimeError("无法创建任务用量记录")


def _active_runs(db: Session, *, tenant_id: int, user_id: int) -> int:
    value = db.scalar(
        select(func.count())
        .select_from(AgentTask)
        .where(
            AgentTask.tenant_id == tenant_id,
            AgentTask.user_id == user_id,
            AgentTask.status.in_((TASK_STATUS_QUEUED, TASK_STATUS_RUNNING)),
        )
    )
    return int(value or 0)


def admit_run(
    db: Session, *, tenant_id: int, user_id: int, commit: bool = True
) -> QuotaPolicy:
    """创建/重试任务前的原子准入；超限抛 AgentTaskQuotaExceeded。"""
    if not settings.AGENT_TASK_QUOTA_ENABLED:
        return _env_policy()

    policy = resolve_policy(db, tenant_id=tenant_id, user_id=user_id)
    today = date.today()
    row = _locked_usage_row(db, tenant_id=tenant_id, user_id=user_id, usage_date=today)
    minute = _minute_epoch()
    if row.minute_epoch != minute:
        row.minute_epoch = minute
        row.minute_count = 0

    try:
        if policy.enabled:
            if policy.max_concurrent_runs > 0:
                active = _active_runs(db, tenant_id=tenant_id, user_id=user_id)
                if active >= policy.max_concurrent_runs:
                    raise AgentTaskQuotaExceeded(
                        "concurrent",
                        f"同时在跑的任务已达上限 {policy.max_concurrent_runs} 个",
                        limit=policy.max_concurrent_runs,
                        used=active,
                        retry_after=60,
                    )
            if (
                policy.runs_per_day > 0
                and row.runs_started >= policy.runs_per_day
            ):
                raise AgentTaskQuotaExceeded(
                    "runs_per_day",
                    f"今日任务次数已达上限 {policy.runs_per_day} 次",
                    limit=policy.runs_per_day,
                    used=row.runs_started,
                    retry_after=_seconds_until_tomorrow(),
                )
            if (
                policy.tokens_per_day > 0
                and row.tokens_used >= policy.tokens_per_day
            ):
                raise AgentTaskQuotaExceeded(
                    "tokens_per_day",
                    f"今日 token 用量已达上限 {policy.tokens_per_day}",
                    limit=policy.tokens_per_day,
                    used=row.tokens_used,
                    retry_after=_seconds_until_tomorrow(),
                )
            if (
                policy.max_creates_per_minute > 0
                and row.minute_count >= policy.max_creates_per_minute
            ):
                raise AgentTaskQuotaExceeded(
                    "creates_per_minute",
                    f"每分钟最多创建 {policy.max_creates_per_minute} 个任务",
                    limit=policy.max_creates_per_minute,
                    used=row.minute_count,
                    retry_after=60 - int(time.time()) % 60,
                )
    except AgentTaskQuotaExceeded:
        db.rollback()
        raise

    row.runs_started += 1
    row.minute_count += 1
    if commit:
        db.commit()
    return policy


def add_tokens(
    *, tenant_id: int, user_id: int, tokens: int, db: Optional[Session] = None
) -> None:
    """任务结束后累计 token；失败只记日志，不影响任务终态。

    传入 db 时复用调用方会话（任务收尾已经提交），避免多开连接；
    不传时自己开事务，供独立记账场景使用。
    """
    amount = int(tokens or 0)
    if amount <= 0:
        return
    own_session = db is None
    session = db or SessionLocal()
    try:
        row = _locked_usage_row(
            session, tenant_id=tenant_id, user_id=user_id, usage_date=date.today()
        )
        row.tokens_used += amount
        session.commit()
    except Exception:  # noqa: BLE001 - 用量记账不能反过来打断任务收尾
        session.rollback()
        log.warning(
            "任务 token 用量记账失败：tenant=%s user=%s tokens=%s",
            tenant_id,
            user_id,
            amount,
            exc_info=True,
        )
    finally:
        if own_session:
            session.close()


def refund_run(db: Session, *, tenant_id: int, user_id: int) -> None:
    """并发重复创建时退回预占的一次运行额度。"""
    try:
        row = db.scalar(
            select(AgentTaskUsageDaily)
            .where(
                AgentTaskUsageDaily.tenant_id == tenant_id,
                AgentTaskUsageDaily.user_id == user_id,
                AgentTaskUsageDaily.usage_date == date.today(),
            )
            .with_for_update()
        )
        if row is None:
            return
        row.runs_started = max(0, int(row.runs_started or 0) - 1)
        row.minute_count = max(0, int(row.minute_count or 0) - 1)
        db.commit()
    except Exception:  # noqa: BLE001 - 退回失败只记日志，不能影响幂等响应
        db.rollback()
        log.warning(
            "任务运行额度退回失败：tenant=%s user=%s", tenant_id, user_id, exc_info=True
        )


def total_tokens(usage: Optional[dict]) -> int:
    if not isinstance(usage, dict):
        return 0
    try:
        total = int(usage.get("total_tokens") or 0)
    except (TypeError, ValueError):
        total = 0
    if total > 0:
        return total
    try:
        return max(
            0,
            int(usage.get("prompt_tokens") or 0)
            + int(usage.get("completion_tokens") or 0),
        )
    except (TypeError, ValueError):
        return 0


def upsert_policy(
    db: Session,
    *,
    tenant_id: int,
    user_id: int = TENANT_DEFAULT_USER_ID,
    max_concurrent_runs: Optional[int] = None,
    runs_per_day: Optional[int] = None,
    tokens_per_day: Optional[int] = None,
    max_creates_per_minute: Optional[int] = None,
    enabled: Optional[bool] = None,
) -> AgentTaskQuotaPolicy:
    row = db.scalar(
        select(AgentTaskQuotaPolicy).where(
            AgentTaskQuotaPolicy.tenant_id == tenant_id,
            AgentTaskQuotaPolicy.user_id == user_id,
        )
    )
    if row is None:
        row = AgentTaskQuotaPolicy(tenant_id=tenant_id, user_id=user_id)
        db.add(row)
    if max_concurrent_runs is not None:
        row.max_concurrent_runs = max(0, int(max_concurrent_runs))
    if runs_per_day is not None:
        row.runs_per_day = max(0, int(runs_per_day))
    if tokens_per_day is not None:
        row.tokens_per_day = max(0, int(tokens_per_day))
    if max_creates_per_minute is not None:
        row.max_creates_per_minute = max(0, int(max_creates_per_minute))
    if enabled is not None:
        row.enabled = bool(enabled)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        row = db.scalar(
            select(AgentTaskQuotaPolicy).where(
                AgentTaskQuotaPolicy.tenant_id == tenant_id,
                AgentTaskQuotaPolicy.user_id == user_id,
            )
        )
        if row is None:
            raise
        if max_concurrent_runs is not None:
            row.max_concurrent_runs = max(0, int(max_concurrent_runs))
        if runs_per_day is not None:
            row.runs_per_day = max(0, int(runs_per_day))
        if tokens_per_day is not None:
            row.tokens_per_day = max(0, int(tokens_per_day))
        if max_creates_per_minute is not None:
            row.max_creates_per_minute = max(0, int(max_creates_per_minute))
        if enabled is not None:
            row.enabled = bool(enabled)
        db.commit()
    db.refresh(row)
    return row


def usage_snapshot(
    db: Session, *, tenant_id: int, user_id: int, usage_date: Optional[date] = None
) -> Optional[dict]:
    day = usage_date or date.today()
    row = db.scalar(
        select(AgentTaskUsageDaily).where(
            AgentTaskUsageDaily.tenant_id == tenant_id,
            AgentTaskUsageDaily.user_id == user_id,
            AgentTaskUsageDaily.usage_date == day,
        )
    )
    if row is None:
        return None
    return {
        "usage_date": row.usage_date.isoformat(),
        "runs_started": int(row.runs_started or 0),
        "tokens_used": int(row.tokens_used or 0),
        "minute_epoch": int(row.minute_epoch or 0),
        "minute_count": int(row.minute_count or 0),
    }
