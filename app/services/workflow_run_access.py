"""运行记录正文（inputs/outputs/节点正文）的数据权限。

运行元数据（状态、错误码、耗时、触发人）对同租户可见；运行正文涉及的知识库
和上传文件则按查看者**当前**的权限重新判定：

- 触发人：允许（元数据与正文）；
- 超级管理员：本租户内允许；
- 其他查看者：只有对本次运行涉及的全部知识库/文件仍有权限时才允许；
- 没有知识库/文件等受控数据源：正文与元数据同级（同租户可见）；
- 存量/无法确定范围：只给触发人 + 超级管理员（保守兜底）。

只在这里做判定，API 层不要各自实现一套。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import select

from app.models.workflow import WfWorkflowRun
from app.models.workflow_input_asset import WfInputAsset
from app.services import permission_service


@dataclass(frozen=True)
class RunPayloadScope:
    known: bool
    kb_ids: tuple[int, ...] = ()
    asset_ids: tuple[int, ...] = ()
    unknown: bool = False


def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _collect_kb_ids(graph: dict[str, Any]) -> tuple[set[int], bool]:
    """从图（含迭代子图）收集知识库节点引用的 kb_id。返回 (ids, unknown)。"""
    kb_ids: set[int] = set()
    unknown = False

    def walk(current: Any, depth: int) -> None:
        nonlocal unknown
        if depth > 10:
            unknown = True
            return
        if not isinstance(current, dict):
            return
        for node in current.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            node_type = str(node.get("type") or "")
            data = node.get("data") if isinstance(node.get("data"), dict) else {}
            if node_type == "knowledge_retrieval":
                raw = data.get("kb_id")
                if raw in (None, "", 0):
                    continue
                kb_id = _positive_int(raw)
                if kb_id is not None:
                    kb_ids.add(kb_id)
                else:
                    # kb_id 可能是运行时变量；静态扫描不知道具体库，按未知处理
                    unknown = True
            elif node_type == "iteration":
                subgraph = data.get("subgraph")
                if isinstance(subgraph, dict):
                    walk(subgraph, depth + 1)

    walk(graph, 0)
    return kb_ids, unknown


def collect_payload_scope(graph_dsl: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
    """采集一次运行正文涉及的受控资源，写入 WfWorkflowRun.payload_scope_json。

    扫描失败不能让运行失败，但必须标记 `unknown=True`，读取正文时按保守规则处理。
    """
    try:
        kb_ids, kb_unknown = _collect_kb_ids(graph_dsl if isinstance(graph_dsl, dict) else {})
    except Exception:  # noqa: BLE001 - 扫描异常不应阻断运行
        kb_ids, kb_unknown = set(), True
    try:
        from app.core.workflow_engine import asset_materializer

        # 输入和节点配置都可能直接引用 asset://id（例如文档提取节点的静态文件）。
        asset_ids = asset_materializer.collect_asset_ids(inputs)
        asset_ids.update(asset_materializer.collect_asset_ids(graph_dsl))
        asset_unknown = False
    except Exception:  # noqa: BLE001 - 输入结构异常/超限：正文范围未知
        asset_ids, asset_unknown = set(), True
    return {
        "version": 1,
        "kb_ids": sorted(kb_ids),
        "asset_ids": sorted(asset_ids),
        "unknown": bool(kb_unknown or asset_unknown),
    }


def parse_payload_scope(run: WfWorkflowRun) -> Optional[RunPayloadScope]:
    """解析运行上的数据范围；None 表示存量/未知范围。"""
    raw = getattr(run, "payload_scope_json", None)
    if not isinstance(raw, dict):
        return None
    kb_ids: set[int] = set()
    asset_ids: set[int] = set()
    for key, target in (("kb_ids", kb_ids), ("asset_ids", asset_ids)):
        values = raw.get(key)
        if not isinstance(values, list):
            continue
        for value in values:
            number = _positive_int(value)
            if number is not None:
                target.add(number)
    return RunPayloadScope(
        known=True,
        kb_ids=tuple(sorted(kb_ids)),
        asset_ids=tuple(sorted(asset_ids)),
        unknown=bool(raw.get("unknown")),
    )


def _scope_visible(
    db,
    run: WfWorkflowRun,
    viewer,
    scope: Optional[RunPayloadScope],
    *,
    visible_kb_ids: Optional[set[int]] = None,
    asset_rows: Optional[dict[int, WfInputAsset]] = None,
) -> bool:
    if viewer is None or int(getattr(viewer, "tenant_id", 0)) != int(run.tenant_id):
        return False
    if bool(getattr(viewer, "is_superuser", False)):
        return True
    # 存量记录或扫描失败：无法证明没有敏感资源，正文只给触发人。
    if scope is None or not scope.known or scope.unknown:
        return int(getattr(viewer, "user_id", 0)) == int(run.created_by)
    # 没有受控数据源：正文与元数据同级。
    if not scope.kb_ids and not scope.asset_ids:
        return True
    if int(getattr(viewer, "user_id", 0)) == int(run.created_by):
        return True

    if scope.kb_ids:
        if visible_kb_ids is None:
            visible_kb_ids = set(permission_service.visible_kb_ids(db, viewer))
        if not set(scope.kb_ids).issubset(visible_kb_ids):
            return False

    if scope.asset_ids:
        if asset_rows is None:
            asset_rows = {
                row.id: row
                for row in db.scalars(
                    select(WfInputAsset).where(
                        WfInputAsset.id.in_(scope.asset_ids),
                        WfInputAsset.tenant_id == int(run.tenant_id),
                    )
                ).all()
            }
        for asset_id in scope.asset_ids:
            row = asset_rows.get(asset_id)
            if row is None or int(row.workflow_id) != int(run.workflow_id):
                return False
            # 上传文件没有独立可见性，上传者是当前的“数据所有者”；触发人已在上方放行。
            if int(row.uploader_id) != int(getattr(viewer, "user_id", 0)):
                return False
    return True


def can_view_run_payload(db, run: WfWorkflowRun, viewer) -> bool:
    return _scope_visible(db, run, viewer, parse_payload_scope(run))


def payload_visibility_map(db, runs: list[WfWorkflowRun], viewer) -> dict[int, bool]:
    """批量计算运行正文可见性，避免列表页对每条运行重复查可见知识库/资产。"""
    if not runs:
        return {}
    scopes = {int(run.id): parse_payload_scope(run) for run in runs}
    kb_ids: set[int] = set()
    asset_ids: set[int] = set()
    for scope in scopes.values():
        if scope is not None and scope.known and not scope.unknown:
            kb_ids.update(scope.kb_ids)
            asset_ids.update(scope.asset_ids)

    visible_kbs: Optional[set[int]] = None
    if kb_ids and viewer is not None and not bool(getattr(viewer, "is_superuser", False)):
        visible_kbs = set(permission_service.visible_kb_ids(db, viewer))

    asset_rows: dict[int, WfInputAsset] = {}
    if asset_ids and viewer is not None and not bool(getattr(viewer, "is_superuser", False)):
        asset_rows = {
            row.id: row
            for row in db.scalars(
                select(WfInputAsset).where(
                    WfInputAsset.id.in_(asset_ids),
                    WfInputAsset.tenant_id == int(getattr(viewer, "tenant_id", 0)),
                )
            ).all()
        }

    result: dict[int, bool] = {}
    for run in runs:
        result[int(run.id)] = _scope_visible(
            db,
            run,
            viewer,
            scopes[int(run.id)],
            visible_kb_ids=visible_kbs,
            asset_rows=asset_rows,
        )
    return result
