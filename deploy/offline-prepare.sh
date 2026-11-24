#!/usr/bin/env bash
#
# 离线部署包制作（在“有外网、有 Docker”的机器上执行）
#
#   bash deploy/offline-prepare.sh --output=/opt/enjiu-offline
#   bash deploy/offline-prepare.sh --gpu --output=/opt/enjiu-offline-gpu   # TEI + FunASR GPU 版
#
# 产物：
#   images.tar.gz            全部 Docker 镜像（基础服务 + 自建镜像 + 沙箱 + execd）
#   docling-models.tar.gz    文档解析模型（含 RapidOCR）
#   funasr-models.tar.gz     语音/视频转写模型
#   tei-data.tar.gz          bge-m3 向量模型（TEI 缓存）
#   manifest.env             镜像名与版本（离线安装时自动套用）
#   SHA256SUMS               校验和
#
# 离线服务器上执行：
#   bash deploy/install.sh --domain=ai.example.com --offline-bundle=/opt/enjiu-offline
#
set -euo pipefail

SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
cd "$(dirname "$0")"
DEPLOY_DIR="$(pwd)"
ENV_FILE="${DEPLOY_DIR}/.env"
EXAMPLE_FILE="${DEPLOY_DIR}/.env.full.example"
BUNDLE="${DEPLOY_DIR}/offline-bundle"
USE_GPU=0

for arg in "$@"; do
  case "$arg" in
    --output=*) BUNDLE="${arg#*=}" ;;
    --gpu) USE_GPU=1 ;;
    -h|--help)
      sed -n '2,20p' "$SELF" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "未知参数：$arg（用 --help 查看用法）" >&2
      exit 1
      ;;
  esac
done

log()  { printf "\n\033[1;34m[prepare]\033[0m %s\n" "$1"; }
warn() { printf "\033[1;33m[prepare]\033[0m %s\n" "$1"; }
die()  { printf "\033[1;31m[prepare]\033[0m %s\n" "$1" >&2; exit 1; }

command -v docker >/dev/null 2>&1 || die "需要 Docker"
docker compose version >/dev/null 2>&1 || die "需要 Docker Compose v2"
if [ "$USE_GPU" -eq 1 ]; then
  command -v nvidia-smi >/dev/null 2>&1 || die "GPU 离线包需要制作机有 NVIDIA 驱动"
  nvidia-smi >/dev/null 2>&1 || die "nvidia-smi 执行失败"
  docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -qi nvidia     || die "Docker 未配置 NVIDIA runtime（需要 nvidia-container-toolkit）"
fi

gen_secret() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 24
  else
    head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}

get_env() {
  awk -v key="$1" 'BEGIN{FS="="} $1==key {sub(/^[^=]*=/, ""); print; exit}' "$ENV_FILE"
}

set_env() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp)"
  awk -v k="$key" -v v="$value" '
    BEGIN { FS = OFS = "=" }
    $1 == k { print k "=" v; found = 1; next }
    { print }
    END { if (!found) print k "=" v }
  ' "$ENV_FILE" > "$tmp"
  mv "$tmp" "$ENV_FILE"
}

render_file() {
  local src="$1" dst="$2"; shift 2
  cp "$src" "$dst"
  local pair key value tmp
  for pair in "$@"; do
    key="${pair%%=*}"
    value="${pair#*=}"
    tmp="$(mktemp)"
    awk -v k="$key" -v v="$value" '
      {
        out = ""; rest = $0
        while ((i = index(rest, k)) > 0) {
          out = out substr(rest, 1, i - 1) v
          rest = substr(rest, i + length(k))
        }
        print out rest
      }
    ' "$dst" > "$tmp"
    mv "$tmp" "$dst"
  done
}

has_profile() {
  case ",$(get_env COMPOSE_PROFILES)," in
    *",$1,"*) return 0 ;;
    *) return 1 ;;
  esac
}

# ── 1. 准备制作机的 .env（不会打进离线包）────────────────────────────────
if [ ! -f "$ENV_FILE" ]; then
  cp "$EXAMPLE_FILE" "$ENV_FILE"
fi
while IFS= read -r key; do
  set_env "$key" "$(gen_secret)"
done < <(grep -E '^[A-Z0-9_]+=__GENERATE__$' "$ENV_FILE" | cut -d= -f1 || true)
if [ "$(get_env LLM_API_KEY)" = "__REQUIRED__" ] || [ -z "$(get_env LLM_API_KEY)" ]; then
  # 制作离线包不需要真实模型 Key；仅用于让 compose 通过必填校验
  set_env LLM_API_KEY "offline-prep-not-used"
fi

# 模型兜底只保留 LLM_MODEL 一个入口；记忆未单独指定时跟随它
LLM_MODEL_VALUE="$(get_env LLM_MODEL)"
if [ -z "$LLM_MODEL_VALUE" ]; then
  LLM_MODEL_VALUE="deepseek-flash"
  set_env LLM_MODEL "$LLM_MODEL_VALUE"
fi
if [ -z "$(get_env MEM0_LLM_MODEL)" ]; then
  set_env MEM0_LLM_MODEL "$LLM_MODEL_VALUE"
fi
if [ "$(get_env DSH_REF)" = "main" ] || [ "$(get_env DSH_REF)" = "master" ]; then
  warn "DSH_REF 指向会移动的分支；任务引擎使用 dsh 原生 subagent，建议固定到包含 @deepseek-ai/dsh-subagent 的 tag（默认 dsh-v0.2.2-rc.2）"
fi
DOMAIN="$(get_env DOMAIN)"
case "$DOMAIN" in
  ""|ai.example.com) set_env DOMAIN "offline.local" ;;
esac

HOST_IP="$(get_env OPENSANDBOX_HOST_IP)"
if [ "$HOST_IP" = "__HOST_IP__" ] || [ -z "$HOST_IP" ]; then
  HOST_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
  [ -n "$HOST_IP" ] || HOST_IP="127.0.0.1"
  set_env OPENSANDBOX_HOST_IP "$HOST_IP"
fi

sed "s/__SANDBOX_HOST_IP__/${HOST_IP}/g" \
  sandbox/sandbox.toml.template > sandbox/sandbox.toml
render_file mem0/config.yaml.template mem0/config.yaml \
  "__LLM_API_KEY__=$(get_env LLM_API_KEY)" \
  "__LLM_BASE_URL__=$(get_env LLM_BASE_URL)" \
  "__MEM0_LLM_MODEL__=$(get_env MEM0_LLM_MODEL)" \
  "__MEM0_EMBED_MODEL__=$(get_env MEM0_EMBED_MODEL)" \
  "__MEM0_EMBED_BASE__=$(get_env MEM0_EMBED_BASE)" \
  "__MEM0_EMBED_API_KEY__=$(get_env MEM0_EMBED_API_KEY)" \
  "__MEM0_COLLECTION__=$(get_env MEM0_COLLECTION)"

if has_profile frontend; then
  FRONTEND_CONTEXT="$(get_env FRONTEND_CONTEXT)"
  FRONTEND_CONTEXT="${FRONTEND_CONTEXT:-../../enjiu-mind-frontend}"
  [ -d "${DEPLOY_DIR}/${FRONTEND_CONTEXT}" ] || die "找不到前端目录：${DEPLOY_DIR}/${FRONTEND_CONTEXT}"
fi
if has_profile memory; then
  AGENT_CONTEXT="$(get_env AGENT_ENGINE_CONTEXT)"
  AGENT_CONTEXT="${AGENT_CONTEXT:-../../agent-engine}"
  [ -d "${DEPLOY_DIR}/${AGENT_CONTEXT}" ] || die "找不到 agent-engine 目录：${DEPLOY_DIR}/${AGENT_CONTEXT}"
fi

mkdir -p "$BUNDLE"

# ── 2. 拉取 / 构建全部镜像 ───────────────────────────────────────────────
log "拉取基础镜像"
docker compose pull --ignore-buildable \
  || warn "pull --ignore-buildable 失败（Compose 版本较旧），继续尝试构建"

log "构建沙箱运行时镜像"
SANDBOX_TAG="$(get_env SANDBOX_RUNTIME_IMAGE)"
SANDBOX_TAG="${SANDBOX_TAG:-enjiu-sandbox-runtime:1}"
SANDBOX_EGRESS_TAG="$(get_env SANDBOX_EGRESS_IMAGE)"
SANDBOX_EGRESS_TAG="${SANDBOX_EGRESS_TAG:-opensandbox/egress:v1.1.0}"
docker build -f sandbox/Dockerfile -t "$SANDBOX_TAG" sandbox

log "构建后端 / 前端 / agent-engine 镜像"
docker compose build

log "预拉取 OpenSandbox execd / egress"
docker pull opensandbox/execd:v1.1.0 || warn "execd 拉取失败，离线包将缺少该镜像"
docker pull "$SANDBOX_EGRESS_TAG" || warn "egress 拉取失败，离线包将缺少该镜像"

# ── 3. 下载模型并写入命名卷 ──────────────────────────────────────────────
PROJECT="$(get_env COMPOSE_PROJECT_NAME)"
PROJECT="${PROJECT:-enjiu-mind}"
BACKEND_REF="$(get_env BACKEND_IMAGE):$(get_env IMAGE_TAG)"

if has_profile vector; then
  log "启动 TEI 下载 bge-m3（首次约 2.2GB）"
  docker compose up -d tei
  log "等待 TEI 就绪（最多 30 分钟）"
  tei_http_ok() {
    docker run --rm --network "${PROJECT}_internal" --entrypoint curl       "$BACKEND_REF" -fsS http://tei:80/health >/dev/null 2>&1
  }
  ok=0
  for _ in $(seq 1 360); do
    cid="$(docker compose ps -q tei 2>/dev/null | head -n1)"
    status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid" 2>/dev/null || true)"
    if [ "$status" = "healthy" ] || tei_http_ok; then ok=1; break; fi
    sleep 5
  done
  [ "$ok" -eq 1 ] || die "TEI 未就绪，无法把 bge-m3 打进离线包"
  docker compose stop tei
fi

log "预下载 docling / FunASR / RapidOCR 模型"
docker compose --profile tools run --rm models-init

# ── 4. 导出模型卷 ────────────────────────────────────────────────────────
export_volume() {
  local vol="$1" name
  name="${PROJECT}_${vol}"
  if ! docker volume inspect "$name" >/dev/null 2>&1; then
    warn "卷 ${name} 不存在，跳过"
    return 0
  fi
  log "导出模型卷 ${name}"
  docker run --rm --entrypoint tar \
    -v "${name}:/data" -v "${BUNDLE}:/backup" "$BACKEND_REF" \
    czf "/backup/${vol}.tar.gz" -C /data .
}

export_volume docling-models
export_volume funasr-models
if has_profile vector; then export_volume tei-data; fi

# ── 5. 导出镜像 ──────────────────────────────────────────────────────────
if has_profile vector; then
  if [ "$USE_GPU" -eq 1 ]; then
    log "确保 TEI GPU 镜像已拉取"
    docker pull "$(get_env TEI_GPU_IMAGE)" || die "TEI GPU 镜像拉取失败"
  else
    log "确保 TEI CPU 镜像已拉取"
    docker pull "$(get_env TEI_IMAGE)" || die "TEI CPU 镜像拉取失败"
  fi
fi

log "整理镜像清单"
IMAGES_FILE="${BUNDLE}/images.txt"
{
  docker compose config --images
  echo "$SANDBOX_TAG"
  echo "opensandbox/execd:v1.1.0"
  echo "$SANDBOX_EGRESS_TAG"
} | sort -u > "$IMAGES_FILE"

missing=0
while IFS= read -r image; do
  [ -n "$image" ] || continue
  if ! docker image inspect "$image" >/dev/null 2>&1; then
    warn "镜像不存在：$image"
    missing=1
  fi
done < "$IMAGES_FILE"
[ "$missing" -eq 0 ] || die "有镜像未构建/拉取成功，请处理后重试"

log "导出镜像（约 20GB，耗时长）"
# shellcheck disable=SC2046
docker save $(cat "$IMAGES_FILE") | gzip -1 -c > "${BUNDLE}/images.tar.gz"

# ── 6. 清单与校验和 ──────────────────────────────────────────────────────
BUNDLE_KIND="cpu"
BACKEND_GPU_IMAGE="$(get_env BACKEND_GPU_IMAGE)"
GPU_IMAGE_TAG="$(get_env GPU_IMAGE_TAG)"
TEI_GPU_IMAGE="$(get_env TEI_GPU_IMAGE)"
TORCH_CUDA_INDEX_URL="$(get_env TORCH_CUDA_INDEX_URL)"
GPU_COUNT="$(get_env GPU_COUNT)"
if [ "$USE_GPU" -eq 1 ]; then
  BUNDLE_KIND="gpu"
  BACKEND_GPU_IMAGE="${BACKEND_GPU_IMAGE:-enjiu/mind-backend-gpu}"
  GPU_IMAGE_TAG="${GPU_IMAGE_TAG:-1.0.0-gpu}"
  case "${TEI_GPU_IMAGE:-}" in
    ""|auto|*":gpu-1.8") TEI_GPU_IMAGE="$(detect_tei_gpu_image)" ;;
  esac
  TORCH_CUDA_INDEX_URL="${TORCH_CUDA_INDEX_URL:-https://download.pytorch.org/whl/cu126}"
  GPU_COUNT="${GPU_COUNT:-all}"
fi
cat > "${BUNDLE}/manifest.env" <<EOF
# 由 offline-prepare.sh 生成；离线安装时自动套用镜像名与版本
BUNDLE_KIND=${BUNDLE_KIND}
IMAGE_TAG=$(get_env IMAGE_TAG)
BACKEND_IMAGE=$(get_env BACKEND_IMAGE)
FRONTEND_IMAGE=$(get_env FRONTEND_IMAGE)
AGENT_ENGINE_IMAGE=$(get_env AGENT_ENGINE_IMAGE)
SANDBOX_RUNTIME_IMAGE=${SANDBOX_TAG}
BACKEND_GPU_IMAGE=${BACKEND_GPU_IMAGE}
GPU_IMAGE_TAG=${GPU_IMAGE_TAG}
TEI_GPU_IMAGE=${TEI_GPU_IMAGE}
TORCH_CUDA_INDEX_URL=${TORCH_CUDA_INDEX_URL}
GPU_COUNT=${GPU_COUNT}
EOF

cat > "${BUNDLE}/README.txt" <<'EOF'
恩久智脑离线部署包

离线服务器上执行：
  cd enjiu-mind-backend
  bash deploy/install.sh --domain=你的域名 --offline-bundle=本目录

前提：
- 服务器已安装 Docker 与 Compose v2（离线环境需提前装好）
- 服务器已有 deploy/.env（脚本会从模板生成并生成随机密码）
- 如完全无外网，模型中心请登记内网可达的 LLM/VLM 接口

包内容：
- images.tar.gz             全部镜像
- docling-models.tar.gz     文档解析模型
- funasr-models.tar.gz      语音/视频模型
- tei-data.tar.gz           bge-m3 模型
- manifest.env              镜像版本
- SHA256SUMS                校验和
EOF

log "生成校验和"
( cd "$BUNDLE" && sha256sum images.tar.gz docling-models.tar.gz funasr-models.tar.gz \
    ${TEI_ARCHIVE:-} manifest.env > SHA256SUMS 2>/dev/null || true )
if [ -f "${BUNDLE}/tei-data.tar.gz" ]; then
  ( cd "$BUNDLE" && sha256sum images.tar.gz docling-models.tar.gz funasr-models.tar.gz \
      tei-data.tar.gz manifest.env > SHA256SUMS )
fi

log "完成：${BUNDLE}"
du -sh "${BUNDLE}"/* 2>/dev/null || true
