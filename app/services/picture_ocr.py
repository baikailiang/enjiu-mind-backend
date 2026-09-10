"""
图片 OCR：把文档里插的图片认成文字。

docling 只在「整个文件就是一张图」时会 OCR（走 StandardPdfPipeline 的 IMAGE 分支）；
文档**内部**插的图片是另一回事：

- PDF 里嵌的图，版面后处理会把落在 PICTURE 区域内的文字 cluster 收成图片的 children
  并从正文流里删掉（docling utils/layout_postprocessor.py），导出 Markdown 时
  图片序列化器只输出图注与占位符，OCR 到的文字进不了正文；
- Word / PPT / Excel / HTML 走 SimplePipeline，那条管道里根本没有 OCR 环节。

所以这些图里的字（截图里的报错、贴图的参数表、拍照的铭牌）对检索完全不可见。
本模块补的就是这一段：解析完成后，对已经落盘的配图逐张跑一次 OCR，
认出的文字并进正文一起分块、向量化。

引擎用 RapidOCR（ONNXRuntime + PP-OCRv6），模型随包自带、纯离线，
不依赖 HuggingFace，也不产生任何 API 费用。引擎和模型都很重，只在 worker 里用。
"""
import logging
from pathlib import Path
from typing import Any, Optional

from app.core.config import settings

log = logging.getLogger(__name__)

# 引擎实例常驻复用：构造要加载三个 ONNX 模型（检测 / 方向分类 / 识别），
# 每张图重建一次会把耗时翻好几倍
_engine: Optional[Any] = None


def is_enabled() -> bool:
    """配图 OCR 的总开关。关掉则只把图片原样提取出来，不认字。"""
    return settings.PICTURE_OCR_ENABLED


def _get_engine() -> Any:
    """建 RapidOCR 引擎。没装依赖时给一句能照着做的提示。"""
    global _engine
    if _engine is not None:
        return _engine

    try:
        from rapidocr import RapidOCR
    except ImportError as exc:  # pragma: no cover - 依赖缺失时的提示
        raise RuntimeError(
            "未安装 rapidocr，无法对文档配图做 OCR：pip install rapidocr onnxruntime"
        ) from exc

    params: dict[str, Any] = {"Global.text_score": settings.PICTURE_OCR_MIN_SCORE}
    # 独立配图 OCR 与 docling OCR 共用同一份明确目录，不使用 rapidocr 包内默认目录。
    # 这是个平铺目录（model_root_dir / <模型文件名>.onnx，没有子层级），
    # 检测 / 方向分类 / 识别三个模型共用它，文件已存在且校验通过就不会重新下载。
    # 模型从 ModelScope 拉（不是 HuggingFace），国内网络可直连
    model_dir = settings.PICTURE_OCR_MODEL_ROOT
    if not model_dir:
        raise RuntimeError(
            "未配置 RapidOCR 模型目录，拒绝使用 rapidocr 包内默认目录"
        )
    Path(model_dir).mkdir(parents=True, exist_ok=True)
    params["Global.model_root_dir"] = model_dir

    log.info(
        "加载 RapidOCR 引擎：模型目录=%s 置信度下限=%s",
        model_dir,
        settings.PICTURE_OCR_MIN_SCORE,
    )
    _engine = RapidOCR(params=params)
    return _engine


def _too_small(image_path: Path) -> bool:
    """图太小就不用认了：图标、分隔线、项目符号占了配图的大头，认不出东西还费时间。"""
    try:
        from PIL import Image

        with Image.open(image_path) as image:
            width, height = image.size
    except Exception:  # noqa: BLE001 - 读不出尺寸就交给 OCR 自己处理
        return False
    limit = settings.PICTURE_OCR_MIN_PIXELS
    return width < limit or height < limit


def ocr_image(image_path: Path) -> str:
    """认一张图里的文字，返回拼好的一段文本；认不出就返回空串。

    单张图失败只记日志、返回空串——一张配图认不出不该让整篇文档导入失败。
    """
    try:
        result = _get_engine()(str(image_path))
    except Exception:  # noqa: BLE001 - 单张图的失败不该中断整篇解析
        log.warning("配图 OCR 失败，已跳过：%s", image_path.name, exc_info=True)
        return ""

    texts = getattr(result, "txts", None) or ()
    scores = getattr(result, "scores", None) or ()
    picked: list[str] = []
    for index, text in enumerate(texts):
        cleaned = str(text or "").strip()
        if not cleaned:
            continue
        # RapidOCR 自己已按 text_score 过滤过一轮，这里再挡一次低置信度的碎片
        score = scores[index] if index < len(scores) else 1.0
        if score is not None and float(score) < settings.PICTURE_OCR_MIN_SCORE:
            continue
        picked.append(cleaned)
    return " ".join(picked)


def ocr_images(image_paths: list[Path]) -> list[tuple[Path, str]]:
    """逐张认字，返回 [(图片路径, 认出的文字)]，只保留认出东西的。

    带一个张数上限（PICTURE_OCR_MAX_IMAGES）：一篇几百页的 PDF 可能有上百张配图，
    逐张认字会把解析时间拖得很长，超出上限的部分跳过并记一条日志。
    """
    if not image_paths or not is_enabled():
        return []

    limit = max(0, settings.PICTURE_OCR_MAX_IMAGES)
    candidates = [p for p in image_paths if not _too_small(p)]
    skipped_small = len(image_paths) - len(candidates)
    truncated = 0
    if limit and len(candidates) > limit:
        truncated = len(candidates) - limit
        candidates = candidates[:limit]

    results: list[tuple[Path, str]] = []
    for image_path in candidates:
        text = ocr_image(image_path)
        if text:
            results.append((image_path, text))

    log.info(
        "配图 OCR 完成：配图=%d 认出文字=%d 跳过小图=%d 超限跳过=%d",
        len(image_paths),
        len(results),
        skipped_small,
        truncated,
    )
    return results
