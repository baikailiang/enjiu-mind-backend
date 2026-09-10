"""
模型下载相关的环境变量：仓库地址与缓存根目录。

docling 经 HuggingFace Hub 拉模型，FunASR 默认经 ModelScope（也可切成 HF）。
huggingface_hub 在自己被 import 时就把 HF_ENDPOINT / HF_HOME 读成模块级常量
（见 huggingface_hub.constants），之后再改环境变量不生效。所以各解析模块都必须
在 import 自己的重依赖之前先调用 `configure()`。

本模块刻意只依赖 settings，不 import 任何模型库，这样谁先谁后都不会踩到顺序问题。
"""
import logging
import os
from pathlib import Path

from app.core.config import settings

log = logging.getLogger(__name__)

_configured = False


def configure() -> None:
    """把仓库地址与模型缓存目录写进环境变量。重复调用无副作用。

    HuggingFace 侧（root 取自 settings.DOCLING_MODEL_ROOT，按操作系统二选一）：
      <root>/hf       -> HF_HOME，docling 的版面 / 表格 / 公式模型落在 <root>/hf/hub；
                         FunASR 用 hub=hf 时也只能落在这里（HF_HOME 一个进程只有一个值）
      <root>/docling  -> DOCLING_CACHE_DIR，docling 预下载 OCR 模型时用
    ModelScope 侧（root 取自 settings.FUNASR_MODEL_ROOT）：
      <root>          -> MODELSCOPE_CACHE，FunASR 的模型落在 <root>/models
    RapidOCR 侧（root 取自 settings.PICTURE_OCR_MODEL_ROOT）：
      <root>          -> 独立图片 OCR 与 docling OCR 共用的模型目录
    留空则各自沿用默认位置（~/.cache/huggingface、~/.cache/docling、~/.cache/modelscope）。
    RapidOCR 不允许留空：没有显式目录且没有 DOCLING_MODEL_ROOT 时会报错，防止模型落到包内默认目录。

    Settings 已经按环境变量优先级解析完成，因此这里直接写入最终值，避免
    worker 启动时遗留的同名变量让 `.env` 配置静默失效。外部环境变量仍然优先，
    因为它们在 Settings 解析阶段已经覆盖了 `.env`。
    """
    global _configured
    if _configured:
        return

    if settings.HF_ENDPOINT:
        os.environ["HF_ENDPOINT"] = settings.HF_ENDPOINT
    else:
        # 空值表示使用 huggingface.co 官方地址；清掉 worker 继承的旧镜像值，
        # 避免本次配置为空却仍然命中一个已经失效的 endpoint。
        os.environ.pop("HF_ENDPOINT", None)

    root = settings.DOCLING_MODEL_ROOT
    if root:
        hf_home = Path(root) / "hf"
        docling_cache = Path(root) / "docling"
        # 提前建目录：盘不存在或没有写权限时在这里就报错，
        # 而不是等模型下载到一半才失败
        hf_home.mkdir(parents=True, exist_ok=True)
        docling_cache.mkdir(parents=True, exist_ok=True)
        os.environ["HF_HOME"] = str(hf_home)
        os.environ["DOCLING_CACHE_DIR"] = str(docling_cache)
    else:
        # 空值表示使用库默认目录；清掉 worker 继承的旧路径，避免配置已清空
        # 但本进程仍沿用上一套缓存位置。
        os.environ.pop("HF_HOME", None)
        os.environ.pop("DOCLING_CACHE_DIR", None)

    funasr_root = settings.FUNASR_MODEL_ROOT
    if funasr_root:
        # 提前建目录，理由同上：早报错好过下到一半才失败
        Path(funasr_root).mkdir(parents=True, exist_ok=True)
        os.environ["MODELSCOPE_CACHE"] = funasr_root
        if settings.FUNASR_HUB != "ms":
            # hub=hf 时 FunASR 走 huggingface_hub，落点由 HF_HOME 决定，
            # 而一个进程只能有一个 HF_HOME（docling 也在用它），所以这个根目录配了也不生效。
            # 与其静默忽略，不如明确告诉运维模型会落到哪儿
            log.warning(
                "FUNASR_MODEL_ROOT=%s 仅在 FUNASR_HUB=ms 时生效；"
                "当前 FUNASR_HUB=%s，FunASR 模型会跟 docling 共用 HF 缓存 %s",
                funasr_root,
                settings.FUNASR_HUB,
                os.environ.get("HF_HOME", "~/.cache/huggingface"),
            )
    else:
        os.environ.pop("MODELSCOPE_CACHE", None)

    ocr_root = settings.PICTURE_OCR_MODEL_ROOT
    if not ocr_root:
        raise RuntimeError(
            "未配置 RapidOCR 模型目录。请设置 PICTURE_OCR_MODEL_DIR_WIN / "
            "PICTURE_OCR_MODEL_DIR_LINUX，或配置 DOCLING_MODEL_ROOT "
        )
    Path(ocr_root).mkdir(parents=True, exist_ok=True)

    log.info(
        "模型下载配置：HF_ENDPOINT=%s HF_HOME=%s DOCLING_CACHE_DIR=%s "
        "MODELSCOPE_CACHE=%s PICTURE_OCR_MODEL_ROOT=%s",
        os.environ.get("HF_ENDPOINT", "<官方站>"),
        os.environ.get("HF_HOME", "<默认 ~/.cache/huggingface>"),
        os.environ.get("DOCLING_CACHE_DIR", "<默认 ~/.cache/docling>"),
        os.environ.get("MODELSCOPE_CACHE", "<默认 ~/.cache/modelscope>"),
        ocr_root,
    )
    _configured = True
