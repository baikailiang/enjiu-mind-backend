"""
文档解析：把上传的文档转成 Markdown + 图片，交给知识库索引。

只在 worker 进程里被 import（见 `import_task_service._parse_document`），
因为 docling 首次 import 要好几秒，不该拖慢 API 启动。

音频不走 docling，在 `parse_document` 里分流给 `audio_transcriber` 做 ASR 转写；
视频同理分流给 `video_processor`（转写 + 可选抽帧）。
"""

import codecs
import logging
from pathlib import Path

from app.services import model_env

log = logging.getLogger(__name__)

# 必须在 import docling 之前：模型经 huggingface_hub 下载，
# 而镜像地址与缓存目录是在 huggingface_hub 被 import 时读成模块级常量的
model_env.configure()

import re
import warnings
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling.document_converter import (
    DocumentConverter,
    ImageFormatOption,
    PdfFormatOption,
)

from app.core.config import settings
from app.services.document_formats import (
    DOCLING_FORMAT_NAMES,
    is_audio,
    is_image,
    is_plain_text,
    is_video,
)
from app.services.transcript import TranscriptSegment, VisualShot
# 只为了 ParseResult 上的类型标注；模块本身很轻（问答对解析器反过来只在函数内部
# 才 import 本模块，没有循环导入）
from app.services.qa_document import QaPair

warnings.filterwarnings("ignore", category=UserWarning, module="pydantic")


@dataclass
class ParseResult:
    markdown: str
    markdown_path: Path
    image_paths: list[Path]
    # 音频转写出的句子片段（带绝对起止毫秒），只有音频分支会填。
    # 上层拿它做向量化，见 `import_task_service._index_audio_segments`
    audio_segments: list[TranscriptSegment] = field(default_factory=list)
    # 视频转写出的句子片段，只有视频分支会填。
    # 与音频分开是因为两者写进向量库的 media_type 不同，上层要能分辨
    video_segments: list[TranscriptSegment] = field(default_factory=list)
    # 视频的画面描述（开了画面理解才有），同样带绝对起止毫秒。
    # 上层拿它和 video_segments 一起做向量化，见 `_index_video_segments`
    visual_shots: list[VisualShot] = field(default_factory=list)
    # 解析阶段实际用到的模型（版面解析 / ASR / 画面理解），供任务结果详情展示
    models_used: list[dict[str, str]] = field(default_factory=list)
    # 配图的 OCR 与深度理解文字：{图片文件名: 追加进正文的引用块 Markdown}
    picture_texts: dict[str, str] = field(default_factory=dict)
    # 问答对文档解析出的问答对（向导选了「问答对文档」才有）。
    # 上层拿它做向量化：**一组问答一块**，见 `qa_document.chunk_pairs`
    qa_pairs: list[QaPair] = field(default_factory=list)


def _enabled_formats() -> list[InputFormat]:
    """把 document_formats 声明的格式名解析成 InputFormat 成员。

    枚举成员在 docling 各小版本之间有增减，取不到就跳过并记一条日志，
    不让整个 worker 起不来。
    """
    formats: list[InputFormat] = []
    missing: list[str] = []
    for name in DOCLING_FORMAT_NAMES:
        fmt = getattr(InputFormat, name, None)
        if fmt is None:
            missing.append(name)
        else:
            formats.append(fmt)
    if missing:
        log.warning(
            "当前 docling 版本不认识这些输入格式，已跳过：%s", ", ".join(missing)
        )
    return formats


def _set_option(options: Any, names: tuple[str, ...], value: Any) -> None:
    """给流水线选项赋值，只认对象上真实存在的字段名。

    docling 换版本时经常改选项名（比如公式识别就有 do_formula_detection /
    do_formula_enrichment 两种写法），直接赋值会被 pydantic 拒掉从而炸掉整次解析。
    """
    for name in names:
        if hasattr(options, name):
            try:
                setattr(options, name, value)
            except Exception:  # noqa: BLE001 - 选项不可写就跳过，不影响主流程
                log.warning("流水线选项 %s 赋值失败，已跳过", name, exc_info=True)
            return
    log.info("当前 docling 版本没有 %s 选项，跳过", " / ".join(names))


def _apply_ocr_model_dir(pipeline_options: Any) -> None:
    """强制 docling 的 OCR 使用统一 RapidOCR 模型目录。"""
    model_dir = settings.PICTURE_OCR_MODEL_ROOT
    if not model_dir:
        raise RuntimeError(
            "未配置 RapidOCR 模型目录，无法构建 docling OCR 流水线"
        )
    if not hasattr(pipeline_options, "ocr_options"):
        raise RuntimeError("当前 docling 流水线不支持 ocr_options，无法锁定 OCR 模型目录")

    try:
        from docling.datamodel.pipeline_options import RapidOcrOptions
    except ImportError as exc:  # pragma: no cover - 老版本 docling 没有这个类
        raise RuntimeError(
            "当前 docling 版本不支持 RapidOcrOptions，无法锁定 OCR 模型目录"
        ) from exc

    if "rapidocr_params" not in getattr(RapidOcrOptions, "model_fields", {}):
        raise RuntimeError(
            "当前 docling 的 RapidOcrOptions 不支持 rapidocr_params，"
            "无法锁定 OCR 模型目录"
        )

    Path(model_dir).mkdir(parents=True, exist_ok=True)
    try:
        pipeline_options.ocr_options = RapidOcrOptions(
            rapidocr_params={"Global.model_root_dir": model_dir}
        )
    except Exception as exc:  # noqa: BLE001 - OCR 目录是强制配置，不能静默回退
        raise RuntimeError(
            "无法将 docling OCR 配置为指定 RapidOCR 模型目录"
        ) from exc
    log.info("docling 的 OCR 引擎已指向 RapidOCR，模型目录=%s", model_dir)


def _build_converter(*, ocr: bool) -> DocumentConverter:
    pipeline_options = PdfPipelineOptions()
    # 扫描件 PDF 和纯图片靠 OCR；带文本层的电子版 PDF 不需要再跑一遍
    _set_option(pipeline_options, ("do_ocr",), ocr)
    _set_option(pipeline_options, ("do_table_structure",), True)
    _set_option(
        pipeline_options,
        ("do_formula_enrichment", "do_formula_detection"),
        settings.DOCUMENT_FORMULA_ENRICHMENT,
    )
    _set_option(pipeline_options, ("generate_picture_images",), True)
    _set_option(pipeline_options, ("generate_table_images",), True)
    _set_option(pipeline_options, ("images_scale",), 2.0)
    # OCR 模型目录与插图 OCR 共用一份，避免同一套模型下两遍。
    # 即使本转换器不开 OCR，docling 的 IMAGE 分支仍需要该目录。
    _apply_ocr_model_dir(pipeline_options)

    formats = _enabled_formats()
    format_options: dict[InputFormat, Any] = {}
    if InputFormat.PDF in formats:
        format_options[InputFormat.PDF] = PdfFormatOption(
            pipeline_options=pipeline_options
        )
    if getattr(InputFormat, "IMAGE", None) in formats:
        format_options[InputFormat.IMAGE] = ImageFormatOption(
            pipeline_options=pipeline_options
        )

    log.info(
        "docling 转换器已启用格式：%s（OCR=%s，公式=%s）",
        [f.name for f in formats],
        ocr,
        settings.DOCUMENT_FORMULA_ENRICHMENT,
    )
    return DocumentConverter(allowed_formats=formats, format_options=format_options)


# 转换器按是否 OCR 各缓存一份：构造时会加载版面/表格模型，不能每篇重建。
_converters: dict[bool, DocumentConverter] = {}


def _get_converter(*, ocr: bool) -> DocumentConverter:
    converter = _converters.get(ocr)
    if converter is None:
        converter = _build_converter(ocr=ocr)
        _converters[ocr] = converter
    return converter


def _pdf_pages_without_text(path: Path) -> tuple[int, list[int]]:
    """逐页检测 PDF 文本层，返回 (总页数, 缺文字页的页码列表)。

    每一页都看，而不是抽样：混合型 PDF（前面电子版、后面扫描件）必须逐页
    判断，否则“前几页有字”会让后面的扫描页被整页跳过。缺文字页只表示
    “这一页需要 OCR”，不表示整份文档都要重新 OCR；docling 在 OCR 开启时
    仍会优先使用已有文本层，只对缺文字的页/区域做识别。

    探测失败按“需要 OCR”处理，宁可多做 OCR，也不要漏掉扫描件里的正文。
    """
    try:
        import pypdfium2 as pdfium

        document = pdfium.PdfDocument(str(path))
        try:
            total_pages = len(document)
            if total_pages <= 0:
                return 0, [0]
            minimum = max(1, int(settings.PDF_PAGE_TEXT_MIN_CHARS or 1))
            missing: list[int] = []
            for index in range(total_pages):
                page = document[index]
                text_page = page.get_textpage()
                text = text_page.get_text_range().strip()
                if len(text) < minimum:
                    # 完全空白的页不触发 OCR；有图/有对象的缺字页才视为扫描页
                    try:
                        has_objects = bool(list(page.get_objects()))
                    except Exception:  # noqa: BLE001 - 对象枚举失败按扫描页处理
                        has_objects = True
                    if has_objects:
                        missing.append(index + 1)
            return total_pages, missing
        finally:
            document.close()
    except Exception:  # noqa: BLE001 - 探测失败不阻断解析
        log.warning("PDF 逐页文本层检测失败，按扫描件处理：%s", path, exc_info=True)
        return 0, [0]


# 纯文本按这个顺序试解码。国内的 .txt 相当一部分是 GBK 系编码，
# 直接按 UTF-8 读会抛 UnicodeDecodeError 把整个任务打成失败。
# gb18030 是 GBK / GB2312 的超集，两档基本覆盖实际会遇到的文件
_TEXT_ENCODINGS = ("utf-8-sig", "gb18030")


def _read_plain_text(source_path: Path) -> str:
    """把纯文本文件读成字符串，自己做一层编码兜底。"""
    raw = source_path.read_bytes()
    # 记事本「另存为 -> Unicode」出来的就是带 BOM 的 UTF-16。gb18030 几乎不会解码
    # 失败，会把它当乱码中文吃下去，所以 BOM 必须排在编码猜测之前判
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16")
    for encoding in _TEXT_ENCODINGS:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    # 两档都不行时用替换字符兜底：宁可少数字符变成 U+FFFD，也不让整篇导入失败
    log.warning("纯文本编码识别失败，改用 UTF-8 容错解码：%s", source_path.name)
    return raw.decode("utf-8", errors="replace")


def _picture_texts(
    image_paths: list[Path], config: dict, vlm_record: object = None
) -> dict[str, str]:
    """把每张配图认出 / 理解出的文字，整理成 {图片文件名: 追加进正文的 Markdown}。

    两步都是「有就加、没有就跳过」，任一步失败都不影响正文本身：
    - OCR 取字：本地跑、免费、恒开（PICTURE_OCR_ENABLED 可关）；
    - 深度理解：走多模态厂商 API，只有向导勾选了才做。

    产出的文字用引用块包起来并标明来源，人读 Markdown 时能分清哪些是原文、
    哪些是机器补的；分块时这些行和正文一样会被切进块里参与检索。
    """
    if not image_paths:
        return {}

    from app.services import picture_ocr, picture_understanding

    blocks: dict[str, list[str]] = {}

    def add(image_path: Path, label: str, text: str) -> None:
        body = " ".join(text.split()) if label == "图中文字" else text.strip()
        if not body:
            return
        blocks.setdefault(image_path.name, []).append(f"> **{label}**：{body}")

    for image_path, text in picture_ocr.ocr_images(image_paths):
        add(image_path, "图中文字", text)

    modes, vendor, vlm_model = picture_understanding.options_from_config(config)
    if modes:
        outcome = picture_understanding.understand_pictures(
            image_paths,
            modes=modes,
            vendor=vendor,
            model=vlm_model,
            record=vlm_record,
        )
        for item in outcome.items:
            add(item.image_path, item.label, item.text)
        for note in outcome.notes:
            log.info("配图理解提示：%s", note)

    return {name: "\n>\n".join(lines) for name, lines in blocks.items()}


def _inject_picture_texts(
    markdown: str,
    image_names: list[str],
    picture_texts: dict[str, str],
) -> str:
    """把 `<!-- image -->` 换成图片链接，并在合适的位置附上配图文字。

    **表格单元格里的图片不能把引用块塞进行内**：GFM 遇到空行就认为表格结束，
    直接插入 `\\n\\n> **图中文字**：…` 会把行尾的 `|` 甩到引用块后面，后续
    所有行都脱离表格。这类文字先收集，等整张表结束后再以
    `[//]: # (picture: xxx.png)` 标注来源输出 —— 这是 Markdown 的链接引用
    定义，渲染时不可见，但文字仍留在正文里参与分块与检索。

    表格外的图片保持原行为：图片链接后紧跟配图文字，落在所属章节里。
    """
    remaining = iter(image_names)
    out: list[str] = []
    deferred: list[str] = []
    prev_in_table = False

    def flush_deferred() -> None:
        if not deferred:
            return
        out.append("")
        # 块与块之间留空行：否则后一条引用定义会被当成上一段引用块的懒续行，
        # 标记和文字都会露进渲染结果
        out.append("\n\n".join(deferred))
        out.append("")
        deferred.clear()

    # 用 split("\\n") 而不是 splitlines()：后者会吃掉末尾换行，也会在 \u2028
    # 之类的字符上切行，导致写回的 Markdown 与原文不一致。
    for line in markdown.split("\n"):
        in_table = line.lstrip().startswith("|")
        if prev_in_table and not in_table:
            flush_deferred()

        if "<!-- image -->" not in line:
            out.append(line)
            prev_in_table = in_table
            continue

        def replace(_match: re.Match) -> str:
            name = next(remaining, None)
            if name is None:
                return ""
            block = f"![{Path(name).stem}]({name})"
            extra = picture_texts.get(name)
            if not extra:
                return block
            if in_table:
                deferred.append(f"[//]: # (picture: {name})\n{extra}")
                return block
            return f"{block}\n\n{extra}"

        out.append(re.sub(r"<!-- image -->", replace, line))
        prev_in_table = in_table

    flush_deferred()
    return "\n".join(out)


def _markdown_result(
    output_dir: Path,
    markdown: str,
    image_paths: list[Path],
    audio_segments: Optional[list[TranscriptSegment]] = None,
    video_segments: Optional[list[TranscriptSegment]] = None,
    visual_shots: Optional[list[VisualShot]] = None,
    models_used: Optional[list[dict[str, str]]] = None,
    qa_pairs: Optional[list[QaPair]] = None,
) -> ParseResult:
    """音视频分支的共用收尾：落盘 content.md 并装成 ParseResult。

    文件名与 docling 分支保持一致，下游按 markdown_path 取内容时不用分类型判断。
    """
    md_file_path = output_dir / "content.md"
    md_file_path.write_text(markdown, encoding="utf-8")
    return ParseResult(
        markdown=markdown,
        markdown_path=md_file_path,
        image_paths=image_paths,
        audio_segments=audio_segments or [],
        video_segments=video_segments or [],
        visual_shots=visual_shots or [],
        models_used=models_used or [],
        qa_pairs=qa_pairs or [],
    )


def parse_document(
    source_path: Path,
    output_dir: Path,
    config: Optional[dict] = None,
    progress: Optional[Callable[[str, int, str], None]] = None,
    vlm_record: object = None,
) -> ParseResult:
    """把 PDF / Word / PPT / Excel / 图片 / HTML / Markdown / 纯文本 / 音频 / 视频
    转成 Markdown。

    config 是导入向导传下来的解析配置：视频分支用它区分极速（纯文案）/ 深度
    （文案 + 画面）模式以及画面理解用哪家多模态厂商，音视频分支还用它取
    ASR 精度与说话人识别（向导「媒体处理」那几项）。

    vlm_record 是向导选的那个视觉模型在**模型中心登记的那条记录**：画面理解要用它的
    接口地址与密钥（用户是在模型中心填的，不该要求用户改 .env）。不传则回落服务端
    `VLM_<厂商>_*` 配置。
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    if progress:
        progress("parsing", 10, "正在初始化解析引擎")

    # 问答对文档：向导里明确选了「问答对文档」才走这条，跟扩展名无关——
    # 同一份 .txt 当普通文档还是当问答对，取决于用户的意思，不能靠猜
    from app.services import qa_document

    if qa_document.options_from_config(config or {}):
        if not qa_document.is_qa_document(source_path.name):
            raise ValueError(
                f"「问答对文档」支持 {qa_document.qa_extensions_hint()}，"
                f"当前文件是 {source_path.suffix or '无扩展名'}"
            )
        pairs = qa_document.parse_qa_pairs(source_path)
        if progress:
            progress("parsing", 30, f"识别到 {len(pairs)} 组问答")
        return _markdown_result(
            output_dir,
            qa_document.to_markdown(pairs, source_path.name),
            [],
            qa_pairs=pairs,
        )

    # 纯文本 docling 不认（InputFormat 里没有 TXT），内容本身就是正文，直接落盘
    if is_plain_text(source_path.name):
        return _markdown_result(output_dir, _read_plain_text(source_path), [])

    # 音频交给 ASR，docling 不认这些格式。转写产物只有正文没有图片；
    # 句子片段一并带出去，上层用它做向量化（带时间点，供检索后定位播放）
    if is_audio(source_path.name):
        from app.services import audio_transcriber

        asr_options = audio_transcriber.options_from_config(config or {})
        transcript = audio_transcriber.transcribe(source_path, asr_options)
        if progress:
            progress("transcribing", 30, "语音转写完成")
        # 记录本次实际选用的模型（与 transcribe 内部同一套解析规则），供结果详情展示
        models_used = [
            {"purpose": "语音转写", "model": audio_transcriber.resolve_asr_model(asr_options.tier)}
        ]
        spk_model = audio_transcriber.resolve_spk_model(asr_options.speaker_id)
        if spk_model:
            models_used.append({"purpose": "说话人识别", "model": spk_model})
        return _markdown_result(
            output_dir,
            audio_transcriber.to_markdown(source_path, transcript),
            [],
            transcript.segments,
            models_used=models_used,
        )

    # 视频：极速模式只转写音轨，深度模式再按采样率抽帧、把帧交给多模态厂商描述成
    # 文字，帧按图片产物返回。转写片段与画面描述一并带出去，上层用它们做向量化
    #（都带时间点，供检索后定位播放）
    if is_video(source_path.name):
        from app.services import audio_transcriber, video_processor, vlm_client

        video_options = video_processor.options_from_config(config or {})
        asr_options = audio_transcriber.options_from_config(config or {})
        result = video_processor.process_video(
            source_path,
            output_dir,
            options=video_options,
            vlm_record=vlm_record,
            asr_options=asr_options,
            progress=progress,
        )
        models_used = [
            {"purpose": "语音转写", "model": audio_transcriber.resolve_asr_model(asr_options.tier)}
        ]
        spk_model = audio_transcriber.resolve_spk_model(asr_options.speaker_id)
        if spk_model:
            models_used.append({"purpose": "说话人识别", "model": spk_model})
        if video_options.visual and vlm_client.is_configured(
            video_options.vlm_vendor, model=video_options.vlm_model, record=vlm_record
        ):
            models_used.append(
                {
                    "purpose": "画面理解",
                    "model": vlm_client.resolve_vendor(
                        video_options.vlm_vendor,
                        model=video_options.vlm_model,
                        record=vlm_record,
                    ).model,
                }
            )
        return _markdown_result(
            output_dir,
            result.markdown,
            result.frame_paths,
            video_segments=result.transcript_segments,
            visual_shots=result.visual_shots,
            models_used=models_used,
        )

    if progress:
        progress("parsing", 15, "正在解析文档正文")
    # 电子版 PDF 逐页判断：只要存在缺文字页就开启 OCR（docling 对有文本层的页
    # 继续用文本层），全部页都有文本层时才完全关闭 OCR。
    use_ocr = True
    if source_path.suffix.lower() == ".pdf":
        total_pages, pages_without_text = _pdf_pages_without_text(source_path)
        use_ocr = bool(pages_without_text)
        preview = "、".join(str(page) for page in pages_without_text[:20])
        log.info(
            "PDF 逐页文本层检测：共 %s 页，%s 页缺文字%s → OCR=%s：%s",
            total_pages,
            len(pages_without_text),
            f"（页码 {preview}{'…' if len(pages_without_text) > 20 else ''}）"
            if pages_without_text
            else "",
            "开启" if use_ocr else "关闭",
            source_path.name,
        )
    result = _get_converter(ocr=use_ocr).convert(str(source_path))
    doc = result.document
    if progress:
        progress("parsing", 35, "文档正文解析完成")
    if progress and is_image(source_path.name):
        progress("ocr", 38, "图片文字识别完成")

    # 只有真正落盘成功的图片才进列表，后面的占位符替换按这个顺序消费。
    # 张数上限在“提取”阶段就生效，避免几百页图片型 PDF 先落满磁盘再只处理一部分。
    image_names: list[str] = []
    image_paths: list[Path] = []
    max_pictures = max(0, int(settings.DOCUMENT_MAX_PICTURES or 0))
    pictures_truncated = False
    for index, item in enumerate(doc.pictures):
        if max_pictures and len(image_paths) >= max_pictures:
            pictures_truncated = True
            break
        image = getattr(item, "image", None)
        pil_image = getattr(image, "pil_image", None) if image else None
        if pil_image is None:
            continue
        image_name = f"picture_{index + 1}.png"
        image_path = output_dir / image_name
        try:
            pil_image.save(image_path)
        except Exception:  # noqa: BLE001 - 单张图存不下不该让整篇解析失败
            log.warning("图片保存失败：%s", image_path, exc_info=True)
            continue
        image_names.append(image_name)
        image_paths.append(image_path)

    md_content = doc.export_to_markdown()

    # 配图的文字：OCR 认字（恒开）+ 向导勾选的深度理解。
    # docling 不会把文档内部插图里的字放进正文（PDF 的会被版面后处理吸进 PICTURE，
    # Word/PPT 那条管道压根没有 OCR），所以这一步是补上「图里的信息」
    if progress and image_paths and not is_image(source_path.name):
        progress("ocr", 40, f"正在识别配图文字（{len(image_paths)} 张）")
    picture_texts = _picture_texts(
        image_paths, config or {}, vlm_record=vlm_record
    )
    if progress and image_paths and not is_image(source_path.name):
        progress("ocr", 43, "配图文字识别完成")

    # 逐个把 <!-- image --> 换成真实文件名，并把这张图认出 / 理解出的文字
    # 跟在合适的位置。表格外的图片就地追加，落在所属章节里；表格内的图片
    # 不能这么做（会截断表格），文字改到整张表结束后输出，见 _inject_picture_texts。
    # 不能按占位符序号直接拼 picture_N.png：有些 picture 没有位图（上面被 continue
    # 掉了），那样会生成指向不存在文件的链接。占位符多于已存图片时直接去掉。
    final_md = _inject_picture_texts(md_content, image_names, picture_texts)
    if pictures_truncated and max_pictures:
        final_md += (
            f"\n\n> 文档配图较多，仅提取前 {max_pictures} 张参与检索。"
        )

    md_file_path = output_dir / "content.md"
    md_file_path.write_text(final_md, encoding="utf-8")

    # 结果详情用的模型清单：版面解析引擎 + 配图 OCR + 可选的配图深度理解。
    # 只在对应阶段真的执行时才记录，纯文档没有图片就不出现 OCR / VLM 条目
    models_used: list[dict[str, str]] = [{"purpose": "版面解析", "model": "docling"}]
    from app.services import picture_ocr, picture_understanding, vlm_client

    if image_paths and picture_ocr.is_enabled():
        models_used.append({"purpose": "图片文字识别", "model": "RapidOCR"})
    modes, vendor, vlm_model = picture_understanding.options_from_config(config or {})
    if modes and vlm_client.is_configured(vendor, model=vlm_model, record=vlm_record):
        models_used.append(
            {
                "purpose": "配图理解",
                "model": vlm_client.resolve_vendor(
                    vendor, model=vlm_model, record=vlm_record
                ).model,
            }
        )

    return ParseResult(
        markdown=final_md,
        markdown_path=md_file_path,
        image_paths=image_paths,
        models_used=models_used,
        picture_texts=picture_texts,
    )
