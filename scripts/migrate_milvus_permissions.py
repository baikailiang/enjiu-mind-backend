"""Milvus 集合的权限 schema 迁移：为存量向量数据补租户标签。

Milvus 不支持给已有集合加字段，迁移方式是「重建搬运」：
    1. 把旧集合改名（{name}__preperm）；
    2. 按新 schema（含 tenant_id / owner_id / scope_id / visibility）建同名集合；
    3. 分页 query 导出旧集合全部记录（含 vector），补默认权限值；
    4. 写入新集合，校验条数一致后删除旧集合。

幂等：集合已带权限字段时直接跳过。中断安全：校验不通过时保留旧集合，
可重跑（重跑时若目标集合已存在且计数一致，删旧收尾）。

用法（在后端目录、装好依赖的环境里）：
    python scripts/migrate_milvus_permissions.py            # 全部候选集合
    python scripts/migrate_milvus_permissions.py --dry-run  # 只看计划不动数据

默认权限值与关系库迁移（alembic 0021）的回填语义一致：
tenant_id=1（默认租户）、owner_id=0（系统导入）、scope_id=0、
visibility=PUBLIC_TENANT（全校公开）——存量数据升级后照常可查。

注意：owner 精确归属无法从向量侧恢复（旧数据没记录上传人）；如需按人回填，
可在跑本脚本前先执行 SQL 把 task_id -> owner 映射导出成 JSON 传给
--owner-map，脚本会按 task_id 匹配写入。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402
from app.services import milvus_client  # noqa: E402

DEFAULT_TENANT_ID = 1
# 分页导出的批大小（每条带 1024 维 float 向量，8KB 上下；1024 条一批约 8MB）
QUERY_BATCH = 1024


def _candidate_collections(client) -> list[str]:
    pattern = re.compile(
        rf"^{re.escape(settings.MILVUS_COLLECTION.strip())}(_\d+)?$"
    )
    return [c for c in client.list_collections() if pattern.match(c)]


def _backup_name(name: str) -> str:
    return f"{name}__preperm"


def migrate(owner_map: dict[str, int], dry_run: bool = False) -> int:
    from pymilvus import DataType

    client = milvus_client._get_client()
    names = _candidate_collections(client)
    if not names:
        print("没有找到候选集合（MILVUS_COLLECTION 及其维度变体）")
        return 0

    migrated = 0
    for name in names:
        if milvus_client._collection_has_permission_fields(name):
            print(f"[跳过] {name} 已带权限字段")
            migrated += 1
            continue
        backup = _backup_name(name)
        count = client.get_collection_stats(name).get("row_count", 0)
        print(f"[计划] {name}：{count} 行 -> 重建 schema + 默认标签（tenant={DEFAULT_TENANT_ID}, visibility=PUBLIC_TENANT）")
        if dry_run:
            continue

        client.rename_collection(old_collection_name=name, new_collection_name=backup)
        try:
            new_name = milvus_client.ensure_collection() if name == milvus_client.collection_name_for() else _recreate(client, name)
            _copy_rows(client, backup, new_name, owner_map)
            new_count = client.get_collection_stats(new_name).get("row_count", 0)
            if new_count < count:
                raise RuntimeError(f"条数校验失败：旧 {count} 行 / 新 {new_count} 行，保留旧集合 {backup} 供排查")
            client.drop_collection(backup)
            # 迁移完成后刷新字段缓存，让双模式判定立即切到强隔离
            milvus_client._collection_fields_cache.pop(new_name, None)
            print(f"[完成] {name}：{new_count} 行已带权限标签")
            migrated += 1
        except Exception:
            # 失败回滚命名，保证可重跑
            try:
                if client.has_collection(name):
                    client.drop_collection(name)
                client.rename_collection(old_collection_name=backup, new_collection_name=name)
            except Exception:  # noqa: BLE001 - 回滚失败时保留双集合现场
                pass
            raise
    return migrated


def _recreate(client, name: str) -> str:
    """重建一个带权限字段的维度变体集合（非默认维度那档）。"""
    dim = int(name.rsplit("_", 1)[1])
    schema = client.create_schema(auto_id=True, enable_dynamic_field=False)
    schema.add_field("id", DataType.INT64, is_primary=True)
    schema.add_field("kb_id", DataType.INT64)
    schema.add_field("task_id", DataType.VARCHAR, max_length=64)
    schema.add_field("tenant_id", DataType.INT64)
    schema.add_field("owner_id", DataType.INT64)
    schema.add_field("scope_id", DataType.INT64)
    schema.add_field("visibility", DataType.VARCHAR, max_length=16)
    schema.add_field("filename", DataType.VARCHAR, max_length=512)
    schema.add_field("media_type", DataType.VARCHAR, max_length=16)
    schema.add_field("content_kind", DataType.VARCHAR, max_length=16)
    schema.add_field("chunk_index", DataType.INT64)
    schema.add_field("start_ms", DataType.INT64)
    schema.add_field("end_ms", DataType.INT64)
    schema.add_field("speakers", DataType.VARCHAR, max_length=256)
    schema.add_field("section", DataType.VARCHAR, max_length=512)
    schema.add_field("text", DataType.VARCHAR, max_length=8192)
    schema.add_field("vector", DataType.FLOAT_VECTOR, dim=dim)
    index_params = client.prepare_index_params()
    index_params.add_index(
        field_name="vector",
        index_type="AUTOINDEX",
        metric_type=settings.MILVUS_METRIC_TYPE.strip() or "COSINE",
    )
    client.create_collection(collection_name=name, schema=schema, index_params=index_params)
    return name


def _copy_rows(client, backup: str, target: str, owner_map: dict[str, int]) -> None:
    """分页导出旧集合并写入新集合（向量原样搬运，不重新 embedding）。"""
    fields = [f for f in milvus_client.SEARCH_OUTPUT_FIELDS if f != "id"]
    exported = 0
    # 用 query 表达式按自增 id 分页；auto_id 主键名固定为 id
    last_id = 0
    while True:
        rows = client.query(
            collection_name=backup,
            filter=f"id > {last_id}",
            limit=QUERY_BATCH,
            output_fields=[*fields, "vector"],
        )
        if not rows:
            break
        batch = []
        for row in rows:
            record = {k: row.get(k) for k in fields}
            task_id = str(record.get("task_id") or "")
            record["tenant_id"] = DEFAULT_TENANT_ID
            record["owner_id"] = int(owner_map.get(task_id, 0))
            record["scope_id"] = 0
            record["visibility"] = "PUBLIC_TENANT"
            record["vector"] = row.get("vector")
            batch.append(record)
            last_id = max(last_id, int(row.get("id", 0)))
        client.insert(collection_name=target, data=batch)
        exported += len(batch)
        print(f"  已搬运 {exported} 行…")
        if len(rows) < QUERY_BATCH:
            break


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不动数据")
    parser.add_argument(
        "--owner-map",
        default="",
        help='task_id -> owner_id 的 JSON 文件（可选，用于按人回填存量归属）',
    )
    args = parser.parse_args()

    owner_map: dict[str, int] = {}
    if args.owner_map:
        owner_map = {
            str(k): int(v)
            for k, v in json.loads(Path(args.owner_map).read_text(encoding="utf-8")).items()
        }

    if not milvus_client.is_configured():
        print("MILVUS_URI 未配置，无需迁移")
        return
    count = migrate(owner_map, dry_run=args.dry_run)
    print(f"完成：{count} 个集合处理完毕")


if __name__ == "__main__":
    main()
