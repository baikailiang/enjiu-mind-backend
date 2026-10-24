"""
两条 Haystack 流水线：入库与查询（检索 / RAG）。

入库：
    MediaParser -> MediaChunker -> BgeM3DocumentEmbedder -> MilvusMediaWriter

查询：
    BgeM3TextEmbedder -> MilvusMediaRetriever            （纯检索）
    BgeM3TextEmbedder -> MilvusMediaRetriever -> PromptBuilder -> 大模型  （RAG）

检索结果里音视频带 `start_time`（秒），前端据此把播放器跳到命中的那一段。
RAG 的提示词也会把时间点写进上下文，好让模型在回答里直接引用「第几分几秒讲的」。
"""
import logging
from typing import Any, Optional, Sequence

from haystack import Document, Pipeline
from haystack.components.builders import PromptBuilder

from app.core.config import settings
from app.haystack.components import (
    BgeM3DocumentEmbedder,
    BgeM3TextEmbedder,
    MediaChunker,
    MediaIndexRequest,
    MediaParser,
    MilvusMediaRetriever,
    MilvusMediaWriter,
    VendorChatGenerator,
)
from app.models.ai_model import MODEL_TYPE_LLM
from app.services import ai_model_service, vlm_client
from app.services.embedding_client import EmbeddingConfig

log = logging.getLogger(__name__)

RAG_PROMPT_TEMPLATE = """你是企业知识库的问答助手。请只依据下面提供的资料回答问题。

资料：
{% for doc in documents %}
---
来源：{{ doc.meta.filename }}（{{ doc.meta.media_type }}）
{% if doc.meta.start_time is not none and doc.meta.start_time is defined %}时间点：{{ doc.meta.start_time }} 秒
{% endif %}{% if doc.meta.section %}章节：{{ doc.meta.section }}
{% endif %}{% if doc.meta.speakers %}说话人：{{ doc.meta.speakers }}
{% endif %}内容：{{ doc.content }}
{% endfor %}
---

要求：
1. 只用上面的资料作答，资料里没有的就说「资料里没有提到」，不要编造。
2. 答案末尾用一行列出依据的来源；音频、视频要写上时间点（秒），方便用户直接跳到那一段。
3. 用中文回答，简明直接。

问题：{{ question }}
回答："""


def build_indexing_pipeline(*, delete_existing: bool = True) -> Pipeline:
    """搭入库流水线：解析 -> 分块 -> 向量化 -> 写 Milvus。

    每一步都是薄封装，真正的实现还在 `app/services` 里，与 worker 现有的入库路径
    共用同一套分块器、同一个行构造器、同一个写入函数。
    """
    pipeline = Pipeline()
    pipeline.add_component("parser", MediaParser())
    pipeline.add_component("chunker", MediaChunker())
    pipeline.add_component("embedder", BgeM3DocumentEmbedder())
    pipeline.add_component("writer", MilvusMediaWriter(delete_existing=delete_existing))

    pipeline.connect("parser.request", "chunker.request")
    pipeline.connect("parser.parse_result", "chunker.parse_result")
    pipeline.connect("chunker.documents", "embedder.documents")
    pipeline.connect("embedder.documents", "writer.documents")
    return pipeline


def request_from_task(task: Any) -> MediaIndexRequest:
    """把一条导入任务记录（`KnowledgeImportTask`）转成入库请求。

    注意：这条 Haystack 入库流水线已无生产调用（现网走 `import_task_service`），
    且 `task.source_path` / `task.output_dir` 现在是对象存储 key（`parsed/...`），
    不再是本地路径——若将来重启此流水线，需先经存储适配器取回本地文件。
    """
    import json
    from pathlib import Path

    try:
        config = json.loads(task.config or "{}")
    except (TypeError, ValueError):
        config = {}
    return MediaIndexRequest(
        kb_id=task.kb_id,
        task_id=task.task_id,
        filename=task.filename,
        source_path=Path(task.source_path),
        output_dir=Path(task.output_dir),
        config=config if isinstance(config, dict) else {},
    )


def index_media(request: MediaIndexRequest, *, delete_existing: bool = True) -> dict:
    """跑一遍入库流水线，返回 {写入条数, 集合名, 块数}。"""
    pipeline = build_indexing_pipeline(delete_existing=delete_existing)
    result = pipeline.run({"parser": {"request": request}})
    writer = result.get("writer", {})
    written = int(writer.get("written", 0))
    log.info(
        "Haystack 入库流水线结束：%s task_id=%s 写入 %d 条",
        request.filename,
        request.task_id,
        written,
    )
    return {
        "written": written,
        "collection": writer.get("collection", settings.MILVUS_COLLECTION),
        "documents": writer.get("documents", []),
    }


def build_query_pipeline(
    *,
    top_k: Optional[int] = None,
    kb_id: Optional[int] = None,
    media_types: Optional[Sequence[str]] = None,
    content_kinds: Optional[Sequence[str]] = None,
    embedding_config: Optional[EmbeddingConfig] = None,
) -> Pipeline:
    """搭纯检索流水线：问题 -> 查询向量 -> Milvus 检索。

    embedding_config 是知识库（或模型中心默认）解析出的向量模型配置：查询
    向量必须与库里的向量出自同一个模型，不传时沿用 settings 的 EMBEDDING_*
    环境配置。不需要大模型，配好向量服务与 Milvus 就能用。
    """
    pipeline = Pipeline()
    pipeline.add_component(
        "text_embedder", BgeM3TextEmbedder(embedding_config=embedding_config)
    )
    pipeline.add_component(
        "retriever",
        MilvusMediaRetriever(
            top_k=top_k if top_k is not None else settings.RAG_TOP_K,
            kb_id=kb_id,
            media_types=media_types,
            content_kinds=content_kinds,
        ),
    )
    pipeline.connect("text_embedder.embedding", "retriever.embedding")
    return pipeline


def hit_to_dict(document: Document) -> dict:
    """把命中的 Document 拍平成一个给前端用的字典。

    音视频会带 `start_time`（秒）——前端拿它把播放器 seek 过去；
    文档 / 图片没有这一项，用 `section` 提示命中在哪一节。
    """
    meta = document.meta
    return {
        "text": document.content,
        "score": document.score,
        "kb_id": meta.get("kb_id"),
        "task_id": meta.get("task_id"),
        "filename": meta.get("filename"),
        "media_type": meta.get("media_type"),
        "content_kind": meta.get("content_kind"),
        "chunk_index": meta.get("chunk_index"),
        "section": meta.get("section") or "",
        "speakers": meta.get("speakers") or "",
        # 只有音视频有这三项，文档命中时为 None
        "start_time": meta.get("start_time"),
        "end_time": meta.get("end_time"),
        "start_ms": meta.get("start_ms") if "start_time" in meta else None,
    }


def search(
    query: str,
    *,
    top_k: Optional[int] = None,
    kb_id: Optional[int] = None,
    media_types: Optional[Sequence[str]] = None,
    content_kinds: Optional[Sequence[str]] = None,
    task_ids: Optional[Sequence[str]] = None,
    embedding_config: Optional[EmbeddingConfig] = None,
    permission: Optional[str] = None,
) -> list[dict]:
    """检索：返回命中列表，音视频项带 start_time（秒）。

    这是给上层接口直接调的入口——搜索接口只要把参数转过来、把返回值发出去即可。
    embedding_config 传知识库解析出的向量模型配置（见 build_query_pipeline），
    不传沿用 settings 环境配置。
    """
    pipeline = build_query_pipeline(
        top_k=top_k,
        kb_id=kb_id,
        media_types=media_types,
        content_kinds=content_kinds,
        embedding_config=embedding_config,
    )
    result = pipeline.run(
        {
            "text_embedder": {"text": query},
            "retriever": {
                "query": query,
                "task_ids": list(task_ids) if task_ids else None,
                "permission": permission,
            },
        }
    )
    documents = result.get("retriever", {}).get("documents", [])
    return [hit_to_dict(doc) for doc in documents]


def resolve_llm(
    db: Optional[Any] = None, *, tenant_id: Optional[int] = None
) -> "vlm_client.VendorConfig":
    """解析 RAG 作答用的大模型配置，返回模型中心那条记录对应的完整厂商配置。

    **只认模型中心登记的大语言模型记录**：默认记录优先，其次按 `RAG_LLM_MODEL`
    指定的模型名匹配；接口地址、密钥、模型名都取记录里用户填的值。没有可用记录就
    直接报错，不再回落环境变量 —— 终端用户不可能去配 `.env`，凭据只该来自模型中心。

    `tenant_id` 决定只看哪个组织的记录：本租户的 + 平台级共享的。不传就只认
    平台级 —— 模型是组织私有资源，取不到上下文时绝不能随手拿到别家那条。

    返回 `vlm_client.VendorConfig`（key / label / api_base / model / api_key）：
    生成环节要按地址路由到厂商 SDK，所以除了展示用的 label，密钥也必须一并带出去。

    db 是 SQLAlchemy Session（这里不 import 其类型，避免 haystack 模块依赖 ORM）。
    """
    if db is None:
        raise RuntimeError(
            "RAG 作答要读模型中心登记的大语言模型记录，但调用方没有传 db"
        )
    record = ai_model_service.resolve_registered_model(
        db,
        MODEL_TYPE_LLM,
        tenant_id=tenant_id,
        model_name=settings.RAG_LLM_MODEL.strip() or None,
    )
    if record is None:
        raise RuntimeError(
            "模型中心里没有可用的大语言模型：请到「模型中心 → 深度思考」登记一个并设为默认"
        )
    vendor = vlm_client.resolve_vendor(
        record.vendor, model=record.model_name, record=record
    )
    if not vendor.is_ready:
        raise RuntimeError(
            f"模型中心登记的「{record.name}」不完整"
            f"（缺 {'、'.join(vlm_client.missing_settings(vendor))}），请先在模型中心补全"
        )
    return vendor


def build_rag_pipeline(
    *,
    top_k: Optional[int] = None,
    kb_id: Optional[int] = None,
    media_types: Optional[Sequence[str]] = None,
    content_kinds: Optional[Sequence[str]] = None,
    template: Optional[str] = None,
    db: Optional[Any] = None,
) -> Pipeline:
    """搭 RAG 流水线：检索 -> 拼提示词 -> 大模型作答。

    生成环节用 `VendorChatGenerator`：它按接口地址路由——阿里云百炼一律走
    DashScope SDK（模型中心给百炼登记的地址是 SDK 原生端点 `.../api/v1`，
    拼 `/chat/completions` 会得到非法 URL），智谱 / 火山走各自 SDK，其余
    OpenAI 兼容厂商才用 Haystack 自带的生成器。

    作答模型按 `kb_id` 所属租户解析：检索是租户隔离的，作答模型也得同一个归属，
    否则会出现「用甲组织的库检索、拿乙组织的密钥作答」。
    """
    vendor = resolve_llm(
        db, tenant_id=ai_model_service.kb_tenant_id(db, kb_id) if db else None
    )

    pipeline = build_query_pipeline(
        top_k=top_k, kb_id=kb_id, media_types=media_types, content_kinds=content_kinds
    )
    pipeline.add_component(
        "prompt_builder",
        PromptBuilder(
            template=template or RAG_PROMPT_TEMPLATE,
            required_variables=["question", "documents"],
        ),
    )
    pipeline.add_component(
        "llm",
        VendorChatGenerator(
            api_base=vendor.api_base,
            api_key=vendor.api_key,
            model=vendor.model,
            max_tokens=settings.RAG_MAX_TOKENS,
            timeout=float(settings.RAG_TIMEOUT),
        ),
    )
    pipeline.connect("retriever.documents", "prompt_builder.documents")
    pipeline.connect("prompt_builder.prompt", "llm.prompt")
    log.info("RAG 流水线已就绪：厂商=%s 模型=%s", vendor.label, vendor.model)
    return pipeline


def answer(
    query: str,
    *,
    top_k: Optional[int] = None,
    kb_id: Optional[int] = None,
    media_types: Optional[Sequence[str]] = None,
    content_kinds: Optional[Sequence[str]] = None,
    task_ids: Optional[Sequence[str]] = None,
    db: Optional[Any] = None,
) -> dict:
    """RAG 问答：返回 {答案, 命中来源}。

    来源列表与 `search` 的返回结构一致，音视频项带 start_time，
    前端可以把答案里引用的时间点做成可点击的跳转。
    """
    pipeline = build_rag_pipeline(
        top_k=top_k,
        kb_id=kb_id,
        media_types=media_types,
        content_kinds=content_kinds,
        db=db,
    )
    result = pipeline.run(
        {
            "text_embedder": {"text": query},
            "retriever": {
                "query": query,
                "task_ids": list(task_ids) if task_ids else None,
            },
            "prompt_builder": {"question": query},
        },
        include_outputs_from={"retriever"},
    )
    replies = result.get("llm", {}).get("replies") or []
    documents = result.get("retriever", {}).get("documents", [])
    return {
        "answer": replies[0] if replies else "",
        "sources": [hit_to_dict(doc) for doc in documents],
    }
