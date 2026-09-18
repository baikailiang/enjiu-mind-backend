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
"""
import logging
import re
from typing import Any, Optional, Sequence

from app.core.config import settings

log = logging.getLogger(__name__)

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
) -> dict:
    """拼一条待写入的记录，字段与 `_build_schema` 一一对应（vector 由调用方补上）。

    音频、视频、文档、图片都从这里拼行，保证各路写进去的字段名、截断口径完全一致。
    用不到的字段留默认值：文档没有时间点（start_ms / end_ms 是 0），
    音视频没有章节标题（section 为空）。
    """
    return {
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

    音频、视频、文档、图片共用集合：正文都已经是文本、同一知识库的向量都
    出自它选定的同一个模型（同一维度），放一起才能一次检索同时命中各种资料，
    要只搜某一种时按 media_type 过滤即可。
    """
    from pymilvus import DataType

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
    schema.add_field("speakers", DataType.VARCHAR, max_length=SPEAKERS_MAX_LENGTH)
    schema.add_field("section", DataType.VARCHAR, max_length=SECTION_MAX_LENGTH)
    schema.add_field("text", DataType.VARCHAR, max_length=TEXT_MAX_LENGTH)
    schema.add_field(
        "vector", DataType.FLOAT_VECTOR, dim=dim or settings.EMBEDDING_DIM
    )
    return schema


def ensure_collection(dim: Optional[int] = None) -> str:
    """集合不存在就按 schema 建出来（带向量索引），返回集合名。

    dim 是这个集合要装的向量维度（None 用 EMBEDDING_DIM）。AUTOINDEX 让
    Milvus 自己挑索引类型，standalone 与 Zilliz Cloud 都认；COSINE 与
    归一化向量匹配。已存在则不动，避免覆盖线上数据。
    """
    client = _get_client()
    name = collection_name_for(dim)
    if client.has_collection(name):
        return name

    index_params = client.prepare_index_params()
    index_params.add_index(
        field_name="vector",
        index_type="AUTOINDEX",
        metric_type=settings.MILVUS_METRIC_TYPE.strip() or "COSINE",
    )
    client.create_collection(
        collection_name=name,
        schema=_build_schema(client, dim),
        index_params=index_params,
    )
    log.info(
        "已创建 Milvus 集合：%s（维度 %d）", name, dim or settings.EMBEDDING_DIM
    )
    return name


def delete_by_task(task_id: str, dim: Optional[int] = None) -> None:
    """删掉某个导入任务已写入的记录。

    任务失败重投会重跑解析，不先清一遍就会在库里留下两份同样的分块。

    dim 给了就只清那个维度的集合（导入路径知道自己刚写的是哪一档）；不给则
    把本项目名下所有候选集合（原名 + 各维度后缀）都清一遍——删除任务的地方
    （import_task_service）只知道 task_id，不知道当初写进了哪一档，按 task_id
    过滤删不到就是 0 条，无害。
    """
    if not _SAFE_ID_RE.match(task_id or ""):
        raise RuntimeError(f"task_id 不是合法标识，拒绝拼过滤表达式：{task_id!r}")
    client = _get_client()
    if dim is not None:
        names = [collection_name_for(dim)]
    else:
        pattern = _candidate_collection_re()
        names = [c for c in client.list_collections() if pattern.match(c)]
    for name in names:
        client.delete(
            collection_name=name,
            filter=f'task_id == "{task_id}"',
        )


def insert_rows(rows: list[dict]) -> int:
    """批量写入，返回写入条数。

    集合按 rows 里向量的实际维度选（见 collection_name_for）：维度已经在
    向量化那一步按登记值校验过，写入侧以向量长度为准，调用方不用传维度。
    """
    if not rows:
        return 0
    first_vector = rows[0].get("vector")
    dim = len(first_vector) if isinstance(first_vector, (list, tuple)) and first_vector else None
    client = _get_client()
    name = collection_name_for(dim)
    batch_size = max(1, settings.MILVUS_INSERT_BATCH_SIZE)
    inserted = 0
    for start in range(0, len(rows), batch_size):
        batch = rows[start : start + batch_size]
        client.insert(collection_name=name, data=batch)
        inserted += len(batch)
    log.info("已写入 Milvus：集合=%s 条数=%d", name, inserted)
    return inserted


# 检索时要取回的字段。vector 不取——几 KB 的浮点数组对调用方没用
SEARCH_OUTPUT_FIELDS = (
    "kb_id",
    "task_id",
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
    return " and ".join(parts)


def search(
    vector: Sequence[float],
    *,
    top_k: int = 5,
    kb_id: Optional[int] = None,
    media_types: Optional[Sequence[str]] = None,
    content_kinds: Optional[Sequence[str]] = None,
    task_ids: Optional[Sequence[str]] = None,
) -> list[dict]:
    """按向量做相似检索，返回命中的记录（含相似度 score）。

    只读，不动集合。命中项里的 start_ms 就是音视频的播放定位点，
    前端拿它把播放器 seek 过去；文档命中时该字段为 0，用 section 定位。

    集合按查询向量的长度路由（见 collection_name_for）：查询向量来自哪个
    模型（几维），就去装那个维度向量的集合里搜——不同维度的向量本来也
    没法比相似度。
    """
    if not vector:
        return []
    client = _get_client()
    name = collection_name_for(len(vector))
    expression = build_filter(
        kb_id=kb_id,
        media_types=media_types,
        content_kinds=content_kinds,
        task_ids=task_ids,
    )
    hits = client.search(
        collection_name=name,
        data=[list(vector)],
        limit=max(1, int(top_k)),
        filter=expression,
        output_fields=list(SEARCH_OUTPUT_FIELDS),
    )
    results: list[dict] = []
    for hit in (hits[0] if hits else []):
        # pymilvus 把字段值放在 entity 里，个别版本是平铺的，两种都认
        entity = hit.get("entity") if isinstance(hit, dict) else None
        record = dict(entity) if isinstance(entity, dict) else {
            k: v for k, v in hit.items() if k in SEARCH_OUTPUT_FIELDS
        }
        record["id"] = hit.get("id")
        record["score"] = hit.get("distance", hit.get("score"))
        results.append(record)

    log.info(
        "Milvus 检索完成：集合=%s 过滤=%s 命中=%d/%d",
        name,
        expression or "<无>",
        len(results),
        top_k,
    )
    return results
