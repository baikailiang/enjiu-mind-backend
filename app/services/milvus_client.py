"""
Milvus 对接：音视频与文档分块的向量、元数据落库与检索。

服务端不在本项目内，这里只做客户端对接：连接串、集合建表、按任务清理、批量写入、
向量检索。用官方 SDK pymilvus 的 MilvusClient，pymilvus 只在真正要访问库时才
import，没装 / 没配的环境不会影响 worker 启动。

集合按**向量维度**分开（见 `collection_name_for`）：每个知识库可以在模型中心
各自选向量模型，维度不必都是 settings.EMBEDDING_DIM 那一档——同一个集合的
schema 只能定一个维度，不同维度的向量写不进同一张表。与 EMBEDDING_DIM 相同
的那一档沿用不带后缀的原集合名（存量数据不动），其余维度各自建
`{原名}_{维度}`。检索按查询向量的长度路由到对应集合；写入按 rows 里向量的
实际长度选集合（调用方不用关心）。

集合字段里 start_ms / end_ms 是这套方案的关键：检索命中一条记录后，
前端拿 start_ms 就能直接把播放器 seek 到对应时间点。
检索由 Haystack 的检索组件调用（见 `app/haystack`），本模块只提供最薄的一层。

混合检索：`text` 字段开启中文分词，BM25 Function 由正文自动生成 `sparse`
向量；检索时 dense（`vector`）与 sparse（`sparse`）两路用**同一份**过滤表达式
（含权限）各召回若干条，RRF 融合后再取 top_k。旧集合没有 sparse 字段，无法
原地补字段，下一次索引时按新 schema 重建（不迁移存量向量，需要重新导入）。
重排是可选的（`app/services/rerank_client`），失败一律回退融合顺序。
"""
import logging
import math
import re
from typing import Any, Optional, Sequence

from app.core.config import settings
from app.models.tenant import DEFAULT_TENANT_ID, VISIBILITY_VALUES

log = logging.getLogger(__name__)

# 权限字段是否已落到集合 schema 的进程内缓存（describe_collection 一次）
_collection_fields_cache: dict[str, frozenset[str]] = {}

# 文本字段的上限，建表时写进 schema。单位是 UTF-8 字节数（Milvus 的 max_length
# 按字节算，一个中文字 3 字节），超长文本在写入前按字节截断
TEXT_MAX_LENGTH = 8192
FILENAME_MAX_LENGTH = 512
SPEAKERS_MAX_LENGTH = 256
SECTION_MAX_LENGTH = 512
MEDIA_TYPE_MAX_LENGTH = 16
CONTENT_KIND_MAX_LENGTH = 16

# media_type：这条记录来自哪种文件。检索时按它筛「只搜视频」之类
MEDIA_TYPE_AUDIO = "audio"
MEDIA_TYPE_VIDEO = "video"
MEDIA_TYPE_DOCUMENT = "document"
MEDIA_TYPE_IMAGE = "image"

# content_kind：这条记录的正文是怎么来的。
# transcript = 语音转写出的文案；visual = 多模态模型给画面写的描述；
# text = 文档里本来就有的正文；ocr = 从图片里认出来的文字。
# 视频两种都会有，用它区分「检索命中的是有人在说什么，还是画面上有什么」
CONTENT_KIND_TRANSCRIPT = "transcript"
CONTENT_KIND_VISUAL = "visual"
CONTENT_KIND_TEXT = "text"
CONTENT_KIND_OCR = "ocr"

# RRF 融合的平滑常数（与 Milvus RRFRanker 的默认值一致），以及单路召回的上限：
# 候选再多也只为重排提供选择，最终只返回 top_k，没必要把整个集合拉回来
RRF_K = 60
MAX_CANDIDATE_K = 200

# 过滤表达式里要拼 task_id，先卡死取值范围，避免表达式被拼坏
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_\-]+$")

_client: Optional[Any] = None


def truncate(text: str, limit: int, field: str = "") -> str:
    """按 schema 上限截断。Milvus 的 VARCHAR 超长会直接拒收整批。

    limit 是 UTF-8 字节数（Milvus 的 max_length 就是按字节算的），一个中文字占 3 字节，
    所以不能按字符数截。末尾被切成半个的字符用 errors="ignore" 丢掉。
    真截到东西时记一条日志：正文被截意味着这一块尾部的内容检索不到了，
    该调小分块的字数上限或时间间隔。
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    if field:
        log.warning(
            "%s 超出 Milvus 字段上限，已截断：%d 字节 -> %d 字节",
            field,
            len(encoded),
            limit,
        )
    return encoded[:limit].decode("utf-8", errors="ignore")


def build_row(
    *,
    kb_id: int,
    task_id: str,
    filename: str,
    media_type: str,
    content_kind: str,
    chunk_index: int,
    start_ms: int,
    end_ms: int,
    text: str,
    speakers: str = "",
    section: str = "",
    tenant_id: int = DEFAULT_TENANT_ID,
    owner_id: int = 0,
    scope_id: int = 0,
    visibility: str = "PUBLIC_TENANT",
    scope_type: str = "tenant",
) -> dict:
    """拼一条待写入的记录，字段与 `_build_schema` 一一对应（vector 由调用方补上）。

    音频、视频、文档、图片都从这里拼行，保证各路写进去的字段名、截断口径完全一致。
    用不到的字段留默认值：文档没有时间点（start_ms / end_ms 是 0），
    音视频没有章节标题（section 为空）。

    权限四件套（tenant/owner/scope/visibility）默认值等价于旧语义
    （默认租户 / 系统导入 / 全校公开），老调用方不传也能写新 schema。

    scope_type 只为权限标签 dict 的整体透传兼容（chunk_permission_from
    返回五元组、索引侧 **permission 展开）：Milvus schema 不落这个字段——
    范围组织由 scope_id 唯一承载，图谱侧（DocumentGraph.permission）
    才消费类型名。
    """
    return {
        "tenant_id": int(tenant_id),
        "owner_id": int(owner_id),
        "scope_id": int(scope_id),
        "visibility": truncate(str(visibility), 16),
        "kb_id": int(kb_id),
        "task_id": task_id,
        "filename": truncate(filename, FILENAME_MAX_LENGTH),
        "media_type": media_type,
        "content_kind": content_kind,
        "chunk_index": int(chunk_index),
        "start_ms": int(start_ms),
        "end_ms": int(end_ms),
        "speakers": truncate(speakers, SPEAKERS_MAX_LENGTH),
        "section": truncate(section, SECTION_MAX_LENGTH),
        "text": truncate(
            text,
            TEXT_MAX_LENGTH,
            f"{media_type}/{content_kind} 第 {chunk_index} 块正文",
        ),
    }


def is_configured() -> bool:
    """没配 MILVUS_URI 就当没接向量库，上层跳过整个索引步骤。"""
    return bool(settings.MILVUS_URI.strip())


# 权限四件套字段名（新旧 schema 的判定依据）
_PERMISSION_FIELDS = ("tenant_id", "owner_id", "scope_id", "visibility")


def collection_fields(name: str) -> frozenset[str]:
    """集合的字段名集合（进程内缓存）。

    用于新旧 schema 的双模式兼容：旧集合（迁移前）没有权限字段，写入剥离、
    检索不注入过滤，行为与升级前完全一致；跑完迁移脚本后自动切换到强隔离。
    """
    cached = _collection_fields_cache.get(name)
    if cached is not None:
        return cached
    try:
        client = _get_client()
        fields = frozenset(
            item["name"] for item in client.describe_collection(name).get("fields", [])
        )
    except Exception:  # noqa: BLE001 - 描述失败按旧 schema 处理（保守兼容）
        log.warning("描述集合字段失败，按旧 schema 兼容处理：%s", name, exc_info=True)
        fields = frozenset()
    if fields:
        _collection_fields_cache[name] = fields
    return fields


def _collection_has_permission_fields(name: str) -> bool:
    return all(field in collection_fields(name) for field in _PERMISSION_FIELDS)


def _get_client() -> Any:
    """建连接。MilvusClient 内部自带连接复用，进程内保一个实例就够。"""
    global _client
    if _client is not None:
        return _client

    try:
        from pymilvus import MilvusClient
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给一句能照着做的提示
        raise RuntimeError(
            "未安装 pymilvus，无法写入向量库：pip install pymilvus"
        ) from exc

    kwargs: dict[str, Any] = {
        "uri": settings.MILVUS_URI.strip(),
        "db_name": settings.MILVUS_DB.strip() or "default",
        "timeout": settings.MILVUS_TIMEOUT,
    }
    token = settings.MILVUS_TOKEN.strip()
    if token:
        kwargs["token"] = token

    log.info(
        "连接 Milvus：uri=%s db=%s collection=%s",
        kwargs["uri"],
        kwargs["db_name"],
        settings.MILVUS_COLLECTION,
    )
    _client = MilvusClient(**kwargs)
    return _client


def collection_name_for(dim: Optional[int] = None) -> str:
    """这个维度的向量该进哪个集合。

    与 settings.EMBEDDING_DIM 相同的维度沿用不带后缀的原集合名——存量数据
    都在那个集合里，改名等于把线上的数据丢了；其余维度各自建 `{原名}_{维度}`。
    dim 为 None 表示「按服务端默认那一档」，同样回落原名（EMBEDDING_DIM）。
    """
    base = settings.MILVUS_COLLECTION.strip()
    if dim is None or int(dim) == settings.EMBEDDING_DIM:
        return base
    return f"{base}_{int(dim)}"


def _candidate_collection_re() -> "re.Pattern[str]":
    """匹配「原集合名 或 原集合名_维度」的正则，用于枚举本项目的所有集合。"""
    return re.compile(rf"^{re.escape(settings.MILVUS_COLLECTION.strip())}(_\d+)?$")


def _build_schema(client: Any, dim: Optional[int] = None) -> Any:
    """建表用的 schema。

    id 交给 Milvus 自增；kb_id / task_id / media_type / content_kind 是检索时的
    过滤维度；start_ms / end_ms 是音视频播放定位用的时间点（文档为 0）；
    section 是文档命中时用来显示「在哪一节」的标题路径（音视频为空）；
    vector 的维度按 dim 建（None 用 EMBEDDING_DIM），须与写入的向量一致。

    text 字段开启中文分词，并由 BM25 Function 自动派生 sparse 向量：写入时
    调用方只需要提供正文，稀疏向量由 Milvus 自己算，不需要额外调模型。
    检索侧用同一个 query 文本走 sparse 通道。

    音频、视频、文档、图片共用集合：正文都已经是文本、同一知识库的向量都
    出自它选定的同一个模型（同一维度），放一起才能一次检索同时命中各种资料，
    要只搜某一种时按 media_type 过滤即可。
    """
    from pymilvus import DataType, Function, FunctionType

    schema = client.create_schema(auto_id=True, enable_dynamic_field=False)
    schema.add_field("id", DataType.INT64, is_primary=True)
    schema.add_field("kb_id", DataType.INT64)
    schema.add_field("task_id", DataType.VARCHAR, max_length=64)
    schema.add_field("filename", DataType.VARCHAR, max_length=FILENAME_MAX_LENGTH)
    schema.add_field("media_type", DataType.VARCHAR, max_length=MEDIA_TYPE_MAX_LENGTH)
    schema.add_field(
        "content_kind", DataType.VARCHAR, max_length=CONTENT_KIND_MAX_LENGTH
    )
    schema.add_field("chunk_index", DataType.INT64)
    schema.add_field("start_ms", DataType.INT64)
    schema.add_field("end_ms", DataType.INT64)
    # 多租户权限标签：检索前置过滤的依据（tenant 恒定过滤，visibility 三档 OR）
    schema.add_field("tenant_id", DataType.INT64)
    schema.add_field("owner_id", DataType.INT64)
    schema.add_field("scope_id", DataType.INT64)
    schema.add_field(
        "visibility", DataType.VARCHAR, max_length=16
    )
    schema.add_field("speakers", DataType.VARCHAR, max_length=SPEAKERS_MAX_LENGTH)
    schema.add_field("section", DataType.VARCHAR, max_length=SECTION_MAX_LENGTH)
    schema.add_field(
        "text",
        DataType.VARCHAR,
        max_length=TEXT_MAX_LENGTH,
        enable_analyzer=True,
        analyzer_params={"type": "chinese"},
    )
    # BM25 Function 的输出字段：正文写入时自动生成，不接受手工插入
    schema.add_field("sparse", DataType.SPARSE_FLOAT_VECTOR)
    schema.add_function(
        Function(
            name="text_bm25",
            function_type=FunctionType.BM25,
            input_field_names=["text"],
            output_field_names=["sparse"],
        )
    )
    schema.add_field(
        "vector", DataType.FLOAT_VECTOR, dim=dim or settings.EMBEDDING_DIM
    )
    return schema


def _fields_of(name: str, client: Any) -> frozenset[str]:
    """直接描述集合字段（失败抛异常，与宽松的 `collection_fields` 区分开）。"""
    return frozenset(
        item["name"] for item in client.describe_collection(name).get("fields", [])
    )


def _supports_hybrid(name: str) -> bool:
    """集合是否带 BM25 稀疏字段（旧集合没有，检索时回退纯向量）。"""
    fields = collection_fields(name)
    return "sparse" in fields and "vector" in fields and "text" in fields


def ensure_collection(dim: Optional[int] = None) -> str:
    """集合不存在就按 schema 建出来（带向量 + 稀疏索引），返回集合名。

    dim 是这个集合要装的向量维度（None 用 EMBEDDING_DIM）。AUTOINDEX 让
    Milvus 自己挑索引类型，standalone 与 Zilliz Cloud 都认；COSINE 与
    归一化向量匹配。稀疏索引用 SPARSE_INVERTED_INDEX + BM25，与 BM25 Function
    配套。

    已存在的集合：带 sparse 字段的直接沿用；**旧 schema（无 sparse）重建**。
    Milvus 不支持给已有集合补分词字段，重建是启用混合检索的唯一办法；旧向量
    不迁移（下一次索引会重新写入）。描述集合失败时沿用原集合、不做破坏性操作，
    检索侧会自动回退纯向量。
    """
    client = _get_client()
    name = collection_name_for(dim)
    if client.has_collection(name):
        try:
            fields = _fields_of(name, client)
        except Exception:  # noqa: BLE001 - 读不到 schema 时绝不重建，交给检索侧回退
            log.warning(
                "无法读取集合 %s 的 schema，沿用现有集合（检索将回退纯向量）",
                name,
                exc_info=True,
            )
            return name
        _collection_fields_cache[name] = fields
        if "sparse" in fields:
            return name
        log.warning(
            "集合 %s 是旧 schema（无 BM25 稀疏字段），按混合检索要求重建；"
            "旧向量不迁移，需要重新导入知识库",
            name,
        )
        client.drop_collection(name)
        _collection_fields_cache.pop(name, None)

    index_params = client.prepare_index_params()
    index_params.add_index(
        field_name="vector",
        index_type="AUTOINDEX",
        metric_type=settings.MILVUS_METRIC_TYPE.strip() or "COSINE",
    )
    index_params.add_index(
        field_name="sparse",
        index_type="SPARSE_INVERTED_INDEX",
        metric_type="BM25",
    )
    client.create_collection(
        collection_name=name,
        schema=_build_schema(client, dim),
        index_params=index_params,
    )
    log.info(
        "已创建 Milvus 集合：%s（维度 %d，BM25 稀疏索引）",
        name,
        dim or settings.EMBEDDING_DIM,
    )
    return name


def delete_by_task(
    task_id: str,
    dim: Optional[int] = None,
    media_types: Optional[Sequence[str]] = None,
) -> None:
    """删掉某个导入任务已写入的记录。

    任务失败重投会重跑解析，不先清一遍就会在库里留下两份同样的分块。

    media_types 把删除限定到某几类记录，这是**必须**的：音频 / 视频 / 文档共用
    同一个集合，而导入的索引顺序是「先音视频、后文档」（见 import_task_service）。
    若文档索引按 task_id 无条件清空，会把同一任务刚写进去的 audio / video 行
    整批删掉（真库实测：音视频任务只剩 media_type=document 的行，前端因此永远
    拿不到 media_url / start_time，「跳转到时间点」从根上不可达）。给了
    media_types 就只删这些类型，各索引器只清自己那一类，互不覆盖。
    为 None 时保持原有语义——删除该任务的**所有**行（任务级清理依赖它，见
    haystack/components.py 与 import_task_service 的删除路径）。

    dim 给了就只清那个维度的集合（导入路径知道自己刚写的是哪一档）；不给则
    把本项目名下所有候选集合（原名 + 各维度后缀）都清一遍——删除任务的地方
    （import_task_service）只知道 task_id，不知道当初写进了哪一档，按 task_id
    过滤删不到就是 0 条，无害。
    """
    # 保留原有的 task_id 正则校验语义：build_filter 也会校验 task_id，但它对空串
    # 是「过滤掉、不报错」，而本函数原先对空串是拒绝（会拼出 `task_id in []` 这种
    # 非法表达式），所以这里先显式挡一道，语义与改动前一致
    if not _SAFE_ID_RE.match(task_id or ""):
        raise RuntimeError(f"task_id 不是合法标识，拒绝拼过滤表达式：{task_id!r}")
    # 复用 build_filter 拼表达式：media_type 走它的白名单校验，避免在这里手拼
    # 出注入面（它内部同样对 task_id 过正则，这里只是多一道）
    expression = build_filter(task_ids=[task_id], media_types=media_types)
    client = _get_client()
    if dim is not None:
        names = [collection_name_for(dim)]
    else:
        pattern = _candidate_collection_re()
        names = [c for c in client.list_collections() if pattern.match(c)]
    for name in names:
        client.delete(
            collection_name=name,
            filter=expression,
        )


def delete_by_ids(collection: Optional[str], ids: Sequence[int]) -> None:
    """按主键删除向量；分块编辑/禁用/删除用它。"""
    clean = [int(item) for item in ids if item is not None]
    if not clean:
        return
    client = _get_client()
    names = [collection] if collection else [
        c for c in client.list_collections() if _candidate_collection_re().match(c)
    ]
    for name in names:
        if not name:
            continue
        client.delete(collection_name=name, ids=clean)


def insert_rows_with_ids(rows: list[dict]) -> list[int]:
    """批量写入并返回 Milvus 主键；分块管理需要把主键回写到 MySQL。"""
    if not rows:
        return []
    first_vector = rows[0].get("vector")
    dim = len(first_vector) if isinstance(first_vector, (list, tuple)) and first_vector else None
    client = _get_client()
    name = collection_name_for(dim)
    batch_size = max(1, settings.MILVUS_INSERT_BATCH_SIZE)
    # 旧 schema 集合装不下权限字段：剥离后写入（行为等同升级前），迁移完成
    # 后这里自动恢复完整打标
    if not _collection_has_permission_fields(name):
        log.warning(
            "集合 %s 尚未迁移到权限 schema，本批写入不带权限标签"
            "（请运行 scripts/migrate_milvus_permissions.py）",
            name,
        )
        rows = [
            {k: v for k, v in row.items() if k not in _PERMISSION_FIELDS}
            for row in rows
        ]
    ids: list[int] = []
    for start in range(0, len(rows), batch_size):
        batch = rows[start : start + batch_size]
        result = client.insert(collection_name=name, data=batch)
        if isinstance(result, dict):
            primary_keys = result.get("ids") or []
        else:
            primary_keys = getattr(result, "primary_keys", None) or []
        ids.extend(int(key) for key in primary_keys)
    log.info("已写入 Milvus：集合=%s 条数=%d", name, len(ids) or len(rows))
    return ids


def insert_rows(rows: list[dict]) -> int:
    """批量写入，返回写入条数（保留给不需要主键的调用方）。"""
    return len(insert_rows_with_ids(rows))


# 检索时要取回的字段。vector 不取——几 KB 的浮点数组对调用方没用
SEARCH_OUTPUT_FIELDS = (
    "kb_id",
    "task_id",
    "tenant_id",
    "owner_id",
    "scope_id",
    "visibility",
    "filename",
    "media_type",
    "content_kind",
    "chunk_index",
    "start_ms",
    "end_ms",
    "speakers",
    "section",
    "text",
)

# 允许出现在过滤表达式里的取值，白名单之外的一律拒掉（别让调用方拼表达式）
_ALLOWED_MEDIA_TYPES = frozenset(
    {MEDIA_TYPE_AUDIO, MEDIA_TYPE_VIDEO, MEDIA_TYPE_DOCUMENT, MEDIA_TYPE_IMAGE}
)
_ALLOWED_CONTENT_KINDS = frozenset(
    {
        CONTENT_KIND_TRANSCRIPT,
        CONTENT_KIND_VISUAL,
        CONTENT_KIND_TEXT,
        CONTENT_KIND_OCR,
    }
)


def _in_expr(field: str, values: Sequence[str], allowed: frozenset) -> str:
    """拼 `field in ["a","b"]`，取值必须落在白名单里。"""
    picked = [str(v).strip() for v in values if str(v).strip()]
    unknown = [v for v in picked if v not in allowed]
    if unknown:
        raise RuntimeError(f"{field} 取值不在白名单里：{unknown}")
    quoted = ", ".join(f'"{v}"' for v in picked)
    return f"{field} in [{quoted}]"


def build_filter(
    *,
    kb_id: Optional[int] = None,
    media_types: Optional[Sequence[str]] = None,
    content_kinds: Optional[Sequence[str]] = None,
    task_ids: Optional[Sequence[str]] = None,
    permission: Optional[str] = None,
) -> str:
    """拼检索用的过滤表达式。

    只认这几个维度，且取值都先校验过（数字强转 int、枚举查白名单、task_id 过正则），
    所以不存在把表达式拼坏或被注入的路径。全不传则返回空串（不过滤）。
    """
    parts: list[str] = []
    if kb_id is not None:
        parts.append(f"kb_id == {int(kb_id)}")
    if media_types:
        parts.append(_in_expr("media_type", media_types, _ALLOWED_MEDIA_TYPES))
    if content_kinds:
        parts.append(_in_expr("content_kind", content_kinds, _ALLOWED_CONTENT_KINDS))
    if task_ids:
        picked = [str(t).strip() for t in task_ids if str(t).strip()]
        bad = [t for t in picked if not _SAFE_ID_RE.match(t)]
        if bad:
            raise RuntimeError(f"task_id 不是合法标识，拒绝拼过滤表达式：{bad}")
        quoted = ", ".join(f'"{t}"' for t in picked)
        parts.append(f"task_id in [{quoted}]")
    # 权限前置过滤：permission_service.milvus_prefilter() 拼好的表达式片段，
    # 取值全部来自 int()/白名单，这里只做非空拼接（防泄露的关键闸门，Pre-filtering）
    if permission:
        parts.append(str(permission))
    return " and ".join(parts)


def _hit_get(hit: Any, key: str, default: Any = None) -> Any:
    """从 dict 或 pymilvus 的 Hit 对象里取值（两种形态共用一套读取）。"""
    if isinstance(hit, dict):
        return hit.get(key, default)
    getter = getattr(hit, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except (TypeError, KeyError):
            pass
    return getattr(hit, key, default)


def _search_limit(top_k: int) -> int:
    """单路召回条数：至少 top_k，按配置放大，封顶 MAX_CANDIDATE_K。"""
    try:
        configured = int(settings.RAG_HYBRID_CANDIDATE_K)
    except (TypeError, ValueError):
        configured = top_k
    return max(top_k, min(max(1, configured), MAX_CANDIDATE_K))


def _resolve_rerank_config(kb_id: Optional[int]) -> Any:
    """按知识库所属租户解析重排配置。任何失败都按未启用处理。"""
    if not settings.RAG_RERANK_ENABLED:
        return None
    try:
        from app.db.session import SessionLocal
        from app.services import ai_model_service

        with SessionLocal() as db:
            tenant_id = ai_model_service.kb_tenant_id(db, kb_id)
    except Exception:  # noqa: BLE001 - 取不到归属时只认平台级模型
        log.warning("解析重排模型归属失败，按平台级处理", exc_info=True)
        tenant_id = None
    try:
        from app.services import rerank_client

        return rerank_client.resolve_config(tenant_id=tenant_id)
    except Exception:  # noqa: BLE001 - 重排不可用时按未配置处理
        log.warning("读取重排配置失败，按未启用处理", exc_info=True)
        return None


def _read_hit(
    hit: Any, output_fields: Sequence[str]
) -> tuple[Any, dict, Optional[float]]:
    """命中统一成 (id, 字段, 相似度/距离)。

    pymilvus 各版本返回形态不一：新版本是 Hit 对象（支持 .get），旧版本是 dict；
    字段值在 entity 里或平铺。三种形态统一在这里收口，否则 isinstance(hit, dict)
    判 False 会把全部输出字段丢掉（真实 Milvus 集成测试暴露过的存量 bug）。
    """
    record = dict(_hit_get(hit, "entity") or {})
    # 有些版本把字段摊在 hit 顶层、有些塞进 entity，还可能只塞一部分：
    # 按请求的字段补齐，避免 entity 非空但 vector / 正文缺失时静默丢字段
    for field in output_fields:
        if field not in record:
            value = _hit_get(hit, field)
            if value is not None:
                record[field] = value
    raw_score = _hit_get(hit, "distance", _hit_get(hit, "score"))
    try:
        score = float(raw_score) if raw_score is not None else None
    except (TypeError, ValueError):
        score = None
    return _hit_get(hit, "id"), record, score


def _hit_key(hit_id: Any, record: dict) -> str:
    """融合时用来判断两路命中的是不是同一条记录。"""
    if hit_id is not None:
        return f"id:{hit_id}"
    return f"chunk:{record.get('task_id')}:{record.get('chunk_index')}"


def _cosine(left: Sequence[float], right: Any) -> Optional[float]:
    """余弦相似度。只在稀疏通道命中、拿不到 dense distance 时用来补 score。"""
    try:
        if not isinstance(right, (list, tuple)) or len(left) != len(right):
            return None
        dot = 0.0
        left_norm = 0.0
        right_norm = 0.0
        for a, b in zip(left, right):
            x = float(a)
            y = float(b)
            dot += x * y
            left_norm += x * x
            right_norm += y * y
        if left_norm <= 0 or right_norm <= 0:
            return None
        return dot / (math.sqrt(left_norm) * math.sqrt(right_norm))
    except (TypeError, ValueError):
        return None


def _dense_hits(
    client: Any,
    name: str,
    vector: Sequence[float],
    limit: int,
    expression: str,
    output_fields: Sequence[str],
) -> list[Any]:
    hits = client.search(
        collection_name=name,
        data=[list(vector)],
        anns_field="vector",
        limit=limit,
        filter=expression,
        output_fields=list(output_fields),
        search_params={
            "metric_type": settings.MILVUS_METRIC_TYPE.strip() or "COSINE"
        },
    )
    return list(hits[0] if hits else [])


def _sparse_hits(
    client: Any,
    name: str,
    query_text: str,
    limit: int,
    expression: str,
    output_fields: Sequence[str],
) -> list[Any]:
    """BM25 全文检索。data 直接传查询文本，分词与打分由 Milvus 完成。"""
    hits = client.search(
        collection_name=name,
        data=[query_text],
        anns_field="sparse",
        limit=limit,
        filter=expression,
        output_fields=[*output_fields, "vector"],
        search_params={"metric_type": "BM25"},
    )
    return list(hits[0] if hits else [])


def _dense_records(hits: Sequence[Any], output_fields: Sequence[str]) -> list[dict]:
    records: list[dict] = []
    for hit in hits:
        hit_id, record, distance = _read_hit(hit, output_fields)
        record.pop("vector", None)
        record["id"] = hit_id
        record["score"] = distance
        records.append(record)
    return records


def _fuse_records(
    dense_hits: Sequence[Any],
    sparse_hits: Sequence[Any],
    query_vector: Sequence[float],
    output_fields: Sequence[str],
) -> list[dict]:
    """RRF 融合两路召回。

    score 仍保持「向量余弦相似度」的旧语义：命中同时在 dense 通道里时直接用
    Milvus 返回的 distance；只在 sparse 通道里时用库里的向量现算余弦。这样
    RAG_MIN_SCORE 与工作流节点的阈值不需要改口径，RRF 只决定排序。
    """
    fused: dict[str, dict] = {}
    for rank, hit in enumerate(dense_hits):
        hit_id, record, distance = _read_hit(hit, output_fields)
        record.pop("vector", None)
        record["id"] = hit_id
        record["score"] = distance
        fused[_hit_key(hit_id, record)] = {
            "record": record,
            "rrf": 1.0 / (RRF_K + rank + 1),
            "dense_rank": rank,
            "sparse_rank": None,
        }

    for rank, hit in enumerate(sparse_hits):
        hit_id, record, _ = _read_hit(hit, [*output_fields, "vector"])
        vector_value = record.pop("vector", None)
        key = _hit_key(hit_id, record)
        weight = 1.0 / (RRF_K + rank + 1)
        if key in fused:
            fused[key]["rrf"] += weight
            fused[key]["sparse_rank"] = rank
            continue
        record["id"] = hit_id
        score = _cosine(query_vector, vector_value)
        record["score"] = score if score is not None else 0.0
        fused[key] = {
            "record": record,
            "rrf": weight,
            "dense_rank": None,
            "sparse_rank": rank,
        }

    ranked = sorted(
        fused.values(),
        key=lambda item: (
            -item["rrf"],
            item["dense_rank"] if item["dense_rank"] is not None else 10**9,
            item["sparse_rank"] if item["sparse_rank"] is not None else 10**9,
        ),
    )
    return [item["record"] for item in ranked]


def _rerank_records(
    query_text: str,
    records: list[dict],
    top_k: int,
    config: Optional[Any] = None,
) -> list[dict]:
    """可选重排。未配置 / 失败 / 返回空都原样返回融合顺序，绝不抛错。"""
    if not query_text or not records or config is None:
        return records
    try:
        configured = int(settings.RAG_RERANK_TOP_N)
    except (TypeError, ValueError):
        configured = top_k
    limit = min(len(records), max(top_k, max(1, configured)))
    candidates = records[:limit]
    try:
        from app.services import rerank_client

        order = rerank_client.ranking(
            query_text,
            [str(record.get("text") or "") for record in candidates],
            config=config,
        )
    except Exception:  # noqa: BLE001 - 重排只是锦上添花，不能影响检索
        log.warning("重排失败，沿用融合检索顺序", exc_info=True)
        return records
    if not order:
        return records

    valid: list[int] = []
    seen: set[int] = set()
    for index in order:
        try:
            position = int(index)
        except (TypeError, ValueError):
            continue
        if 0 <= position < len(candidates) and position not in seen:
            seen.add(position)
            valid.append(position)
    if not valid:
        return records
    reordered = [candidates[index] for index in valid]
    reordered.extend(
        record for index, record in enumerate(candidates) if index not in seen
    )
    reordered.extend(records[limit:])
    return reordered


def search(
    vector: Sequence[float],
    *,
    top_k: int = 5,
    kb_id: Optional[int] = None,
    media_types: Optional[Sequence[str]] = None,
    content_kinds: Optional[Sequence[str]] = None,
    task_ids: Optional[Sequence[str]] = None,
    permission: Optional[str] = None,
    query_text: Optional[str] = None,
) -> list[dict]:
    """向量 + BM25 混合检索，返回命中的记录（含相似度 score）。

    只读，不动集合。命中项里的 start_ms 就是音视频的播放定位点，
    前端拿它把播放器 seek 过去；文档命中时该字段为 0，用 section 定位。

    集合按查询向量的长度路由（见 collection_name_for）：查询向量来自哪个
    模型（几维），就去装那个维度向量的集合里搜——不同维度的向量本来也
    没法比相似度。

    dense / sparse 两路使用**同一份**过滤表达式，权限前置过滤对两路同时生效，
    不存在「稀疏通道绕过租户隔离」的路径。query_text 为空或集合还是旧 schema
    时退回纯向量检索，行为与升级前一致。
    """
    if not vector:
        return []
    client = _get_client()
    name = collection_name_for(len(vector))
    text = (query_text or "").strip()
    top_k = max(1, int(top_k))
    expression = build_filter(
        kb_id=kb_id,
        media_types=media_types,
        content_kinds=content_kinds,
        task_ids=task_ids,
        permission=permission,
    )
    # 旧 schema 集合没有权限字段：注入过滤会让 Milvus 报字段不存在。以前这里
    # 降级为「不过滤 + 记 warning」（兼容优先）——但那等于在**无租户过滤**的情况下
    # 检索，是隔离红线不允许的 fail-open：只要集合没迁移，任何人都能查到别人租户
    # 的数据。改为直接抛错拒绝检索，把「兼容」的责任交给迁移脚本，而不是牺牲隔离。
    output_fields = list(SEARCH_OUTPUT_FIELDS)
    has_permission_fields = _collection_has_permission_fields(name)
    if permission and not has_permission_fields:
        raise RuntimeError(
            f"集合 {name} 尚未迁移到权限 schema，拒绝在无租户过滤的情况下检索"
            "（请运行 scripts/migrate_milvus_permissions.py）"
        )
    # permission 为 None 的内部维护场景仍可能落到旧 schema 集合：输出字段里剔除
    # 权限字段，否则 Milvus 会因「请求了不存在的字段」直接报错
    if not has_permission_fields:
        output_fields = [
            f for f in output_fields if f not in _PERMISSION_FIELDS
        ]

    use_hybrid = bool(settings.RAG_HYBRID_ENABLED and text and _supports_hybrid(name))
    # 重排配置按知识库归属解析一次：候选扩容与重排本身必须用同一份配置，
    # 否则会出现「扩了候选但没重排」或反过来。
    rerank_config = _resolve_rerank_config(kb_id) if text else None
    # 重排要用比 top_k 更多的候选，否则「重排」只能在同一批结果里打转
    limit = (
        _search_limit(top_k)
        if (use_hybrid or rerank_config is not None)
        else top_k
    )

    mode = "dense"
    if use_hybrid:
        dense_hits = _dense_hits(client, name, vector, limit, expression, output_fields)
        try:
            sparse_hits = _sparse_hits(
                client, name, text, limit, expression, output_fields
            )
        except Exception:  # noqa: BLE001 - 稀疏通道故障时保住检索可用性
            log.warning(
                "BM25 检索失败，本轮回退纯向量检索：集合=%s", name, exc_info=True
            )
            sparse_hits = []
        if sparse_hits:
            records = _fuse_records(dense_hits, sparse_hits, vector, output_fields)
            mode = "hybrid"
        else:
            records = _dense_records(dense_hits, output_fields)
    else:
        records = _dense_records(
            _dense_hits(client, name, vector, limit, expression, output_fields),
            output_fields,
        )

    try:
        records = _rerank_records(text, records, top_k, rerank_config)
    except Exception:  # noqa: BLE001 - 最外层兜底：重排绝不能把检索带挂
        log.warning("重排环节异常，沿用融合检索顺序", exc_info=True)
    results = records[:top_k]

    log.info(
        "Milvus 检索完成：集合=%s 模式=%s 过滤=%s 命中=%d/%d",
        name,
        mode,
        expression or "<无>",
        len(results),
        top_k,
    )
    return results
