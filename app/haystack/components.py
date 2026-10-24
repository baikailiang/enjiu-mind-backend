"""
把已有的解析 / 分块 / 向量化 / 入库 / 检索逻辑包成 Haystack 2.x 自定义组件。

每个组件都只做三件事：取参数、调 `app/services` 里现成的函数、把结果整理成
Haystack 的数据结构。业务逻辑一行都不在这里，所以这层换掉也不影响 worker 现有的
入库路径（`import_task_service` -> `audio_indexer` / `video_indexer` /
`document_indexer`），两条路产出的 Milvus 记录是同一套字段。

组件清单：

入库侧
  MediaParser            解析文件（音视频转写 / 抽帧 + 画面理解 / docling / OCR）
  MediaChunker           按媒体类型走对应的分块器，产出待入库的 Document
  BgeM3DocumentEmbedder  给 Document 批量补向量
  MilvusMediaWriter      建集合 -> 按 task_id 清旧数据 -> 批量写入

查询侧
  BgeM3TextEmbedder      把问题变成查询向量
  MilvusMediaRetriever   向量检索，命中的音视频带 start_time（秒）
  VendorChatGenerator    RAG 作答：按接口地址路由到厂商官方 SDK（阿里云走 DashScope）
"""
import logging
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Optional, Sequence

from haystack import Document, component

from app.core.config import settings
from app.haystack.documents import document_to_row, row_to_document, to_document
from app.services import (
    document_formats,
    embedding_client,
    embedding_router,
    milvus_client,
    text_chunker,
    transcript_chunker,
)
from app.services.embedding_client import EmbeddingConfig

log = logging.getLogger(__name__)


@dataclass
class MediaIndexRequest:
    """一次入库请求：要解析哪个文件、产物放哪、挂在哪个知识库与任务下。

    字段与 `KnowledgeImportTask` 一一对应，好让 worker 里现成的任务记录可以直接
    转成这个请求（见 `pipelines.request_from_task`）。
    """

    kb_id: int
    task_id: str
    filename: str
    source_path: Path
    output_dir: Path
    # 导入向导原样传下来的配置：ASR 精度、说话人识别、视频模式、切分策略等
    config: dict = field(default_factory=dict)


@component
class MediaParser:
    """解析一个文件，产出 Markdown 正文与（音视频的）时间轴数据。

    直接调 `document_parser.parse_document`，解析逻辑一点没动：
    音频走 FunASR 转写，视频走转写 +（深度模式）抽帧与画面理解，
    文档走 docling，图片走 docling 的 OCR，纯文本直接读。
    """

    @component.output_types(request=MediaIndexRequest, parse_result=Any)
    def run(self, request: MediaIndexRequest) -> dict:
        # docling / funasr 都很重，放到运行时再 import：查询流水线用不到解析组件，
        # 不该因为 import 了本模块就把它们拖起来
        from app.services import document_parser

        result = document_parser.parse_document(
            Path(request.source_path), Path(request.output_dir), request.config
        )
        log.info(
            "Haystack 解析完成：%s Markdown=%d 字 音频片段=%d 视频片段=%d 画面描述=%d",
            request.filename,
            len(result.markdown or ""),
            len(result.audio_segments),
            len(result.video_segments),
            len(result.visual_shots),
        )
        # request 一路带下去，后面的组件就不用各自再接一遍参数
        return {"request": request, "parse_result": result}


@component
class MediaChunker:
    """按媒体类型选分块器，把解析结果切成待入库的 Document。

    - 音频：`transcript_chunker` 时间轴分块（间隔 / 重叠取自向导）
    - 视频：转写文案同上，画面描述本身已是按时间窗口产出的，一段一条
    - 文档 / 图片：`text_chunker` 按向导的切分策略（语义 / 定长）

    每个 Document 的 meta 就是 Milvus 的一行（见 `documents.to_document`），
    音视频块带绝对起止毫秒——这是前端精准跳转播放的依据。
    """

    @component.output_types(documents=list[Document])
    def run(self, request: MediaIndexRequest, parse_result: Any) -> dict:
        filename = request.filename
        if document_formats.is_audio(filename):
            documents = self._audio_documents(request, parse_result)
        elif document_formats.is_video(filename):
            documents = self._video_documents(request, parse_result)
        else:
            documents = self._text_documents(request, parse_result)

        log.info(
            "Haystack 分块完成：%s -> %d 块（%s）",
            filename,
            len(documents),
            ", ".join(sorted({str(d.meta.get("content_kind")) for d in documents}))
            or "无",
        )
        return {"documents": documents}

    def _timeline_documents(
        self,
        request: MediaIndexRequest,
        segments: list,
        media_type: str,
    ) -> list[Document]:
        """音视频转写文案的时间轴分块，音频与视频共用（只有 media_type 不同）。"""
        interval_sec, overlap_sec = transcript_chunker.options_from_config(
            request.config
        )
        chunks = transcript_chunker.chunk_by_timeline(
            segments,
            interval_sec=interval_sec,
            overlap_sec=overlap_sec,
            max_chars=settings.AUDIO_CHUNK_MAX_CHARS,
        )
        return [
            to_document(
                kb_id=request.kb_id,
                task_id=request.task_id,
                filename=request.filename,
                media_type=media_type,
                content_kind=milvus_client.CONTENT_KIND_TRANSCRIPT,
                chunk_index=chunk.index,
                text=chunk.text,
                start_ms=chunk.start_ms,
                end_ms=chunk.end_ms,
                speakers=",".join(chunk.speakers),
            )
            for chunk in chunks
            if chunk.text.strip()
        ]

    def _audio_documents(
        self, request: MediaIndexRequest, parse_result: Any
    ) -> list[Document]:
        return self._timeline_documents(
            request, parse_result.audio_segments, milvus_client.MEDIA_TYPE_AUDIO
        )

    def _video_documents(
        self, request: MediaIndexRequest, parse_result: Any
    ) -> list[Document]:
        documents = self._timeline_documents(
            request, parse_result.video_segments, milvus_client.MEDIA_TYPE_VIDEO
        )
        # 画面描述已经是按时间窗口产出的，一段就是一块，不用再过分块器；
        # chunk_index 在画面这一路里单独从 0 计，与文案块互不干扰
        visual = [shot for shot in parse_result.visual_shots if shot.text.strip()]
        documents += [
            to_document(
                kb_id=request.kb_id,
                task_id=request.task_id,
                filename=request.filename,
                media_type=milvus_client.MEDIA_TYPE_VIDEO,
                content_kind=milvus_client.CONTENT_KIND_VISUAL,
                chunk_index=index,
                text=shot.text,
                start_ms=shot.start_ms,
                end_ms=shot.end_ms,
            )
            for index, shot in enumerate(visual)
        ]
        return documents

    def _text_documents(
        self, request: MediaIndexRequest, parse_result: Any
    ) -> list[Document]:
        """文档与图片：正文都是文本，区别只在 media_type / content_kind。"""
        from app.services import document_indexer

        media_type = document_indexer.resolve_media_type(request.filename)
        content_kind = (
            milvus_client.CONTENT_KIND_OCR
            if media_type == milvus_client.MEDIA_TYPE_IMAGE
            else milvus_client.CONTENT_KIND_TEXT
        )
        options = text_chunker.options_from_config(request.config)
        chunks = text_chunker.chunk_markdown(parse_result.markdown or "", options)
        return [
            to_document(
                kb_id=request.kb_id,
                task_id=request.task_id,
                filename=request.filename,
                media_type=media_type,
                content_kind=content_kind,
                chunk_index=chunk.index,
                text=chunk.text,
                section=chunk.section,
            )
            for chunk in chunks
        ]


@component
class BgeM3DocumentEmbedder:
    """给待入库的 Document 批量补向量。

    调 `embedding_client.embed_texts`：走 OpenAI 兼容的 /embeddings 接口，
    分批、按 index 还原顺序、校验维度都在那边做好了，这里只负责把向量装回 Document。

    embedding_config 是入库用的向量模型配置（知识库解析出的那一份），与
    BgeM3TextEmbedder 同一约定：库里的向量和查询向量必须出自同一个模型。
    """

    def __init__(self, embedding_config: Optional["EmbeddingConfig"] = None):
        self.embedding_config = embedding_config

    @component.output_types(documents=list[Document])
    def run(self, documents: list[Document]) -> dict:
        if not documents:
            return {"documents": []}

        texts = [doc.content or "" for doc in documents]
        vectors = embedding_client.embed_texts(texts, self.embedding_config)
        if len(vectors) != len(documents):
            raise RuntimeError(
                f"向量条数与分块数不一致：分块 {len(documents)}，向量 {len(vectors)}"
            )
        # 用 replace 造新对象而不是就地改 embedding：Haystack 的组件契约要求不改入参，
        # 同一个 Document 实例可能被流水线里别的分支引用
        return {
            "documents": [
                replace(doc, embedding=vector)
                for doc, vector in zip(documents, vectors)
            ]
        }


@component
class BgeM3TextEmbedder:
    """把一句查询变成向量。

    查询向量和库里的向量必须出自同一个模型、同一个向量空间，否则检索结果没有
    意义。embedding_config 传知识库（或模型中心默认）解析出的模型配置——不传
    时沿用 settings 的 EMBEDDING_* 环境配置（与库里的存量数据同源的旧用法）。
    调用走 embedding_router：知识库选了智谱 / 阿里云的模型时，查询也用同一家的
    接口向量化，维度随所选模型走，检索自动路由到对应维度的集合。
    """

    def __init__(self, embedding_config: Optional["EmbeddingConfig"] = None):
        self.embedding_config = embedding_config

    @component.output_types(embedding=list[float])
    def run(self, text: str) -> dict:
        query = (text or "").strip()
        if not query:
            raise RuntimeError("查询内容为空，无法向量化")
        vectors = embedding_router.embed_texts([query], self.embedding_config)
        return {"embedding": vectors[0]}


@component
class MilvusMediaWriter:
    """把带向量的 Document 写进 Milvus。

    顺序与 worker 现有入库路径完全一致：建集合（已存在则不动）-> 按 task_id 清掉
    上一次写的 -> 批量写入。清理这一步是为了让失败重投的任务不在库里留两份。
    """

    def __init__(self, *, delete_existing: bool = True):
        # 关掉的话就是纯追加写：同一个 task_id 反复跑会留多份，
        # 只在明确知道自己在做增量的场合才关
        self.delete_existing = delete_existing

    @component.output_types(written=int, collection=str, documents=list[Document])
    def run(self, documents: list[Document]) -> dict:
        collection = settings.MILVUS_COLLECTION
        if not documents:
            log.info("没有要写入的 Document，跳过")
            return {"written": 0, "collection": collection, "documents": []}

        rows = [document_to_row(doc) for doc in documents]
        task_ids = {str(row.get("task_id") or "") for row in rows}

        collection = milvus_client.ensure_collection()
        if self.delete_existing:
            for task_id in sorted(task_ids):
                milvus_client.delete_by_task(task_id)
        written = milvus_client.insert_rows(rows)
        log.info(
            "Haystack 入库完成：集合=%s 条数=%d task_id=%s",
            collection,
            written,
            ",".join(sorted(task_ids)),
        )
        return {"written": written, "collection": collection, "documents": documents}


@component
class MilvusMediaRetriever:
    """向量 + BM25 混合检索。命中的音视频记录带 `start_time`（秒），前端拿它跳转播放。

    过滤维度只开放 kb_id / media_type / content_kind / task_id 四项，取值在
    `milvus_client.build_filter` 里查白名单后才拼进表达式——这里刻意不做 Haystack
    那种通用 `filters` 字典，避免把 Milvus 的表达式拼接暴露给调用方。
    `query` 是原始查询文本，供 BM25 通道使用；不传时退回纯向量检索。
    """

    def __init__(
        self,
        *,
        top_k: int = 5,
        kb_id: Optional[int] = None,
        media_types: Optional[Sequence[str]] = None,
        content_kinds: Optional[Sequence[str]] = None,
    ):
        self.top_k = top_k
        self.kb_id = kb_id
        self.media_types = list(media_types) if media_types else None
        self.content_kinds = list(content_kinds) if content_kinds else None

    @component.output_types(documents=list[Document])
    def run(
        self,
        embedding: list[float],
        query: Optional[str] = None,
        top_k: Optional[int] = None,
        kb_id: Optional[int] = None,
        media_types: Optional[Sequence[str]] = None,
        content_kinds: Optional[Sequence[str]] = None,
        task_ids: Optional[Sequence[str]] = None,
        permission: Optional[str] = None,
    ) -> dict:
        # 运行时传的优先，没传就用构造时的默认值。permission 是
        # permission_service.milvus_prefilter() 拼好的租户前置过滤表达式，
        # None 表示不过滤（内部维护场景 / 未迁移集合）。
        # query 是原始查询文本，供 BM25 稀疏通道使用；不传则退回纯向量检索
        hits = milvus_client.search(
            embedding,
            top_k=top_k if top_k is not None else self.top_k,
            kb_id=kb_id if kb_id is not None else self.kb_id,
            media_types=media_types if media_types is not None else self.media_types,
            content_kinds=(
                content_kinds if content_kinds is not None else self.content_kinds
            ),
            task_ids=task_ids,
            permission=permission,
            query_text=query,
        )
        documents = [row_to_document(hit) for hit in hits]
        log.info("Haystack 检索命中 %d 条", len(documents))
        return {"documents": documents}


@component
class VendorChatGenerator:
    """RAG 作答的生成环节：提示词 -> 大模型文本，按接口地址路由到厂商官方 SDK。

    **阿里云百炼（`aliyuncs.com`）一律走 DashScope SDK**
    （`dashscope_client.text_generation`）。这一条是必须的：模型中心给百炼登记的
    地址是 SDK 原生端点 `.../api/v1`，用 OpenAI 兼容客户端去拼
    `{base}/chat/completions` 会得到一个非法 URL，也绕开了项目「阿里云一律走
    SDK」的统一口径。智谱（`open.bigmodel.cn`）、火山
    （`ark.cn-beijing.volces.com`）同理走各自 SDK；只有真正的 OpenAI 兼容端点
    才交给 Haystack 自带的 `OpenAIGenerator`。

    路由判据与 `summary_service.chat_text`、各 executors 完全一致——按地址判断，
    不硬编码厂商（统一走 `endpoint_router.classify`，一次判定给出协议归属）。
    注意阿里云用的是「原生端点」判定而不是「是不是阿里云」：兼容端点
    （`.../compatible-mode/v1`）走 OpenAI 兼容协议，见 llm.py 的说明。
    """

    def __init__(
        self,
        *,
        api_base: str,
        api_key: str,
        model: str,
        max_tokens: Optional[int] = None,
        timeout: float = 120.0,
    ) -> None:
        self.api_base = api_base
        self.api_key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self.timeout = timeout

    @component.output_types(replies=list[str])
    def run(self, prompt: str) -> dict:
        # 惰性导入：与包内其它组件一样，不必为了构造组件就拉起这几家的 SDK
        from app.services import (
            dashscope_client,
            endpoint_router,
            volces_client,
            zhipu_client,
        )

        messages = [{"role": "user", "content": prompt}]
        # 归属判定 → SDK 模块。原来是「probe 函数 → 模块」的配对元组，加一家厂商
        # 就要改这里和其它四个调用点；现在只在 endpoint_router 里加一个 kind
        module = {
            endpoint_router.KIND_DASHSCOPE_NATIVE: dashscope_client,
            endpoint_router.KIND_ZHIPU: zhipu_client,
            endpoint_router.KIND_VOLCES: volces_client,
        }.get(endpoint_router.classify(self.api_base).kind)
        if module is not None:
            text, _usage = module.text_generation(
                messages,
                model=self.model,
                api_key=self.api_key,
                api_base=self.api_base,
                max_tokens=self.max_tokens,
            )
            return {"replies": [text]}
        return {"replies": self._openai_compatible(prompt)}

    def _openai_compatible(self, prompt: str) -> list[str]:
        """其余厂商（DeepSeek / Moonshot / 混元 / MiniMax / 千帆…）走 OpenAI 兼容
        端点：沿用 Haystack 自带的 `OpenAIGenerator`，请求/响应结构与旧行为一致。
        """
        from haystack.components.generators import OpenAIGenerator
        from haystack.utils import Secret

        generation_kwargs: dict[str, Any] = {}
        if self.max_tokens:
            generation_kwargs["max_tokens"] = int(self.max_tokens)
        generator = OpenAIGenerator(
            # 密钥来自模型中心（pydantic-settings 读到的值不一定在进程环境变量里），
            # 所以用 from_token 而不是 from_env_var。代价是这条流水线不能 to_dict()
            # 序列化——Haystack 拒绝把明文 token 写进配置，这里也不需要序列化
            api_key=Secret.from_token(self.api_key),
            api_base_url=self.api_base,
            model=self.model,
            timeout=float(self.timeout),
            generation_kwargs=generation_kwargs,
        )
        return list(generator.run(prompt=prompt).get("replies") or [])
