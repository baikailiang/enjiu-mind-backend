#!/usr/bin/env bash
# 预下载解析/转写模型，避免第一次导入文档或音视频时长时间等待。
# 用法（宿主机）：
#   docker compose --profile tools run --rm models-init
set -euo pipefail

echo "[models] HF_ENDPOINT=${HF_ENDPOINT:-https://huggingface.co}"
echo "[models] docling 模型目录：${DOCLING_MODEL_ROOT_LINUX:-默认缓存}"
echo "[models] FunASR 模型目录：${FUNASR_MODEL_ROOT_LINUX:-默认缓存}"

echo "[models] 1/3 预下载 docling（版面/表格/公式，约 1.1GB）..."
python - <<'PY'
from docling.document_converter import DocumentConverter
DocumentConverter()
print("[models] docling 模型已就绪")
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

echo "[models] 完成。TEI 的 bge-m3 会在 tei 容器首次启动时下载到 tei-data 卷。"
