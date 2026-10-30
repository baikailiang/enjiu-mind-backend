# syntax=docker/dockerfile:1.6
#
# 后端全功能镜像：API / Celery worker / beat / 迁移 / 渠道进程共用。
# 构建上下文是仓库根目录，例如：
#   docker build -f deploy/Dockerfile -t enjiu/mind-backend:1.0.0 .
#
# 说明：
# - 先装 CPU 版 torch/torchaudio，避免默认 CUDA 轮子把镜像撑到数 GB；
# - docling / FunASR / RapidOCR 的模型不打进镜像，运行时落到挂载卷；
# - 需要 CUDA 版 torch（GPU 跑 ASR）时把 TORCH_INDEX_URL 换成
#   https://download.pytorch.org/whl/cu124 并确保宿主机有驱动。

ARG PYTHON_IMAGE=python:3.12-slim

FROM ${PYTHON_IMAGE} AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

ARG PIP_INDEX_URL=https://pypi.org/simple
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
ARG TORCH_VERSION=2.11.0
ARG TORCHAUDIO_VERSION=2.11.0

WORKDIR /build

# 先把 requirements 单独拷进来，利用缓存：只改业务代码时不会重装依赖
COPY requirements.txt .

RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/* \
 && python -m venv /opt/venv \
 && . /opt/venv/bin/activate \
 && pip install --upgrade pip setuptools wheel \
 && pip install --index-url "${TORCH_INDEX_URL}" \
      "torch==${TORCH_VERSION}" "torchaudio==${TORCHAUDIO_VERSION}" \
 && pip install --index-url "${PIP_INDEX_URL}" -r requirements.txt

FROM ${PYTHON_IMAGE} AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:${PATH}" \
    TZ=Asia/Shanghai

# 系统库：
# - libgl1 / libglib2.0-0：opencv（RapidOCR）
# - libgomp1：onnxruntime / torch
# - libsndfile1：soundfile（FunASR）
# - tzdata：时区
# - curl：健康检查
# - gosu：入口脚本降权
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      libgl1 libglib2.0-0 libgomp1 libsndfile1 \
      tzdata curl ca-certificates gosu \
 && rm -rf /var/lib/apt/lists/* \
 && ln -snf /usr/share/zoneinfo/${TZ} /etc/localtime \
 && echo "${TZ}" > /etc/timezone

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./
COPY deploy/entrypoint.sh deploy/models-init.sh /app/deploy/
RUN chmod +x /app/deploy/*.sh \
 && useradd --create-home --uid 1000 appuser \
 && mkdir -p /app/uploads /app/parsed /app/.cache /app/global_workspace \
            /data/docling_models /data/funasr_models \
 && chown appuser:appuser /app /app/uploads /app/parsed /app/.cache \
      /app/global_workspace /data/docling_models /data/funasr_models

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=5 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health')"

ENTRYPOINT ["/app/deploy/entrypoint.sh"]
CMD ["api"]
