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
)
from app.services import vlm_client
from app.services.embedding_client import EmbeddingConfig

log = logging.getLogger(__name__)

# 各厂商的默认文本模型（RAG 作答用，与画面理解的视觉模型不是一个）。
# 都是 OpenAI 兼容的 chat/completions 接口，所以地址与密钥直接复用 vlm_client 的厂商配置。
#
# 取值一律选各家的「性价比 / 均衡」那一档，不选旗舰：RAG 是每次提问都要走一遍的
# 高频路径，默认值该偏成本。要用旗舰的把模型名配到 RAG_LLM_MODEL，那个优先。
#
# 这张表和模型中心的厂商目录（`services/model_catalog.VENDOR_MODELS`）是两套东西：
# 目录管的是「界面上让用户挑哪些」，这里管的是「没配 RAG_LLM_MODEL 时用哪个」。
# 但模型名得是真实可用的，所以目录里的清单换代时这里要跟着看一眼——之前就是漏了
# 这一步，目录已经换到新一代、这里还留着 qwen-plus / glm-4-plus 那批老名字。
#
# 只列这几家：其余厂商（deepseek / moonshot / minimax / baidu 等）保持「没有默认值」
# 的现状，走 resolve_llm 里那句报错提示用户显式配 RAG_LLM_MODEL。给它们凭空塞一个
# 默认值会把「没配」这件事悄悄咽掉，不在这次要修的问题里。
DEFAULT_LLM_MODELS = {
    "qwen": "qwen3.7-plus",
    "zhipu": "glm-4.7",
    # 豆包过去只能填控制台里的推理接入点 ID，现在 seed 系列有通用模型名了
    "doubao": "doubao-seed-2-1-turbo",
    # OpenAI 已从模型中心的深度思考 / 视觉理解目录里摘掉，但那只是界面上不再让用户
    # 新选；存量部署可能仍把 RAG 指向 OpenAI，所以这里的默认值保留
    "openai": "gpt-4o-mini",
}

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
    """把一条导入任务记录（`KnowledgeImportTask`）转成入库请求。"""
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
            "retriever": {"task_ids": list(task_ids) if task_ids else None},
        }
    )
    documents = result.get("retriever", {}).get("documents", [])
    return [hit_to_dict(doc) for doc in documents]


def resolve_llm() -> tuple[str, str, str, str]:
    """解析 RAG 作答用的大模型配置，返回（厂商标识，厂商名，接口地址，模型）。

    地址与密钥复用画面理解那套厂商配置（同一个平台、同一个 key，
    OpenAI 兼容接口），只有模型名单独配——文本模型和视觉模型不是一个。
    """
    vendor_key = vlm_client.normalize_vendor(
        settings.RAG_LLM_VENDOR or settings.VLM_VENDOR
    )
    vendor = vlm_client.resolve_vendor(vendor_key)
    model = settings.RAG_LLM_MODEL.strip() or DEFAULT_LLM_MODELS.get(vendor_key, "")
    if not vendor.api_key:
        raise RuntimeError(
            f"未配置 {vendor.label} 的密钥，无法做 RAG 作答："
            f"请设置 VLM_{vendor_key.upper()}_API_KEY"
        )
    if not model:
        raise RuntimeError(
            f"{vendor.label} 没有默认文本模型，请把模型名（豆包填推理接入点 ID）"
            f"配到 RAG_LLM_MODEL"
        )
    return vendor_key, vendor.label, vendor.api_base, model


def build_rag_pipeline(
    *,
    top_k: Optional[int] = None,
    kb_id: Optional[int] = None,
    media_types: Optional[Sequence[str]] = None,
    content_kinds: Optional[Sequence[str]] = None,
    template: Optional[str] = None,
) -> Pipeline:
    """搭 RAG 流水线：检索 -> 拼提示词 -> 大模型作答。

    生成用 Haystack 自带的 OpenAIGenerator，但地址指向配置的国内厂商——
    通义千问 / 智谱 / 豆包 / OpenAI 的 chat/completions 都是这套协议。
    """
    from haystack.components.generators import OpenAIGenerator
    from haystack.utils import Secret

    vendor_key, label, api_base, model = resolve_llm()
    vendor = vlm_client.resolve_vendor(vendor_key)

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
        OpenAIGenerator(
            # 密钥来自 .env（pydantic-settings），不一定在进程环境变量里，
            # 所以用 from_token 而不是 from_env_var。代价是这条流水线不能 to_dict()
            # 序列化——Haystack 拒绝把明文 token 写进配置，这里也不需要序列化
            api_key=Secret.from_token(vendor.api_key),
            api_base_url=api_base,
            model=model,
            timeout=float(settings.RAG_TIMEOUT),
            generation_kwargs={"max_tokens": settings.RAG_MAX_TOKENS},
        ),
    )
    pipeline.connect("retriever.documents", "prompt_builder.documents")
    pipeline.connect("prompt_builder.prompt", "llm.prompt")
    log.info("RAG 流水线已就绪：厂商=%s 模型=%s", label, model)
    return pipeline


def answer(
    query: str,
    *,
    top_k: Optional[int] = None,
    kb_id: Optional[int] = None,
    media_types: Optional[Sequence[str]] = None,
    content_kinds: Optional[Sequence[str]] = None,
    task_ids: Optional[Sequence[str]] = None,
) -> dict:
    """RAG 问答：返回 {答案, 命中来源}。

    来源列表与 `search` 的返回结构一致，音视频项带 start_time，
    前端可以把答案里引用的时间点做成可点击的跳转。
    """
    pipeline = build_rag_pipeline(
        top_k=top_k, kb_id=kb_id, media_types=media_types, content_kinds=content_kinds
    )
    result = pipeline.run(
        {
            "text_embedder": {"text": query},
            "retriever": {"task_ids": list(task_ids) if task_ids else None},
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
