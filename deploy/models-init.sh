#!/usr/bin/env bash
# 预下载解析/转写模型，避免第一次导入文档或音视频时长时间等待。
# 用法（宿主机）：
#   docker compose --profile tools run --rm models-init
set -euo pipefail

# 模型必须落到挂载卷里：否则缓存写在容器内 /root/.cache，容器退出即丢，
# 离线包中的模型卷会是空的，服务器断网时无法解析文档 / 转写音频。
export MODELSCOPE_CACHE="${FUNASR_MODEL_ROOT_LINUX:-/root/.cache/modelscope}"
export HF_HOME="${DOCLING_MODEL_ROOT_LINUX:-/root/.cache/huggingface}"

echo "[models] HF_ENDPOINT=${HF_ENDPOINT:-https://huggingface.co}"
echo "[models] docling 模型目录：${DOCLING_MODEL_ROOT_LINUX:-默认缓存}"
echo "[models] FunASR 模型目录：${FUNASR_MODEL_ROOT_LINUX:-默认缓存}"

echo "[models] 1/3 预下载 docling（版面/表格/公式，约 1.1GB）..."
python - <<'PY'
import os
from pathlib import Path

from docling.utils.model_downloader import download_models

# docling 2.x 的 DocumentConverter() 是懒加载，构造时不下载模型；
# 必须显式 download_models 到挂载卷，否则离线包里的 docling 卷是空的。
root = os.getenv("DOCLING_MODEL_ROOT_LINUX", "/root/.cache/docling")
download_models(output_dir=Path(root), progress=True)
print("[models] docling 模型已就绪：" + root)
PY

echo "[models] 2/3 预下载 FunASR 模型（标准档 + VAD + 标点，约 3GB）..."
python - <<'PY'
import os
from funasr import AutoModel

model = os.getenv("FUNASR_MODEL", "paraformer-zh")
vad = os.getenv("FUNASR_VAD_MODEL", "fsmn-vad")
punc = os.getenv("FUNASR_PUNC_MODEL", "ct-punc")
kwargs = {"model": model, "disable_update": True}
if vad:
    kwargs["vad_model"] = vad
if punc:
    kwargs["punc_model"] = punc
AutoModel(**kwargs)
print("[models] FunASR 标准档已就绪")

advanced = (os.getenv("FUNASR_MODEL_ADVANCED") or "").strip()
if advanced:
    try:
        AutoModel(model=advanced, disable_update=True)
        print("[models] FunASR 高级档已就绪：%s" % advanced)
    except Exception as exc:  # noqa: BLE001
        print("[models] 高级档预下载失败（不影响标准档）：%s" % exc)

spk = (os.getenv("FUNASR_SPK_MODEL") or "").strip()
if spk:
    try:
        AutoModel(model=spk, disable_update=True)
        print("[models] 说话人模型已就绪：%s" % spk)
    except Exception as exc:  # noqa: BLE001
        print("[models] 说话人模型预下载失败（不影响标准档）：%s" % exc)
PY

echo "[models] 3/3 预下载 RapidOCR（约 32MB，随包自带时直接跳过）..."
python - <<'PY'
try:
    from rapidocr import RapidOCR
    RapidOCR()
    print("[models] RapidOCR 已就绪")
except Exception as exc:  # noqa: BLE001
    print("[models] RapidOCR 预热失败（首次 OCR 时会重试）：%s" % exc)
PY

echo "[models] 完成。知识库向量化已移除，不再需要 TEI/bge-m3 模型。"
