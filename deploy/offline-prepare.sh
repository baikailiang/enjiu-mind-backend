#!/usr/bin/env bash
# 恩久智脑 · 精简离线部署包制作（在有外网、有 Docker 的机器上执行）
#
#   bash deploy/offline-prepare.sh --output=/opt/enjiu-offline
#   bash deploy/offline-prepare.sh --gpu --output=/opt/enjiu-offline-gpu
#
# 产物：
#   images.tar.gz            全部镜像（MySQL / Redis / MinIO / 后端 / 可选前端 / nginx / GPU worker）
#   docling-models.tar.gz    文档解析模型（含 RapidOCR）
#   funasr-models.tar.gz     语音/视频转写模型
#   manifest.env             镜像名与版本
#   SHA256SUMS               校验和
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
      sed -n '2,14p' "$SELF" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "未知参数：$arg" >&2; exit 1 ;;
  esac
done

log()  { printf "\n\033[1;34m[prepare]\033[0m %s\n" "$1"; }
warn() { printf "\033[1;33m[prepare]\033[0m %s\n" "$1"; }
die()  { printf "\033[1;31m[prepare]\033[0m %s\n" "$1" >&2; exit 1; }

COMPOSE_ARGS=(-f docker-compose.yml)
if [ "$USE_GPU" -eq 1 ]; then
  COMPOSE_ARGS+=(-f docker-compose.gpu.yml)
fi
dc() { docker compose "${COMPOSE_ARGS[@]}" "$@"; }

command -v docker >/dev/null 2>&1 || die "需要 Docker"
docker compose version >/dev/null 2>&1 || die "需要 Docker Compose v2"
docker info >/dev/null 2>&1 || die "Docker 守护进程未启动或无权限访问"
if [ "$USE_GPU" -eq 1 ]; then
  command -v nvidia-smi >/dev/null 2>&1 || die "GPU 离线包需要制作机有 NVIDIA 驱动"
fi

gen_secret() {
  if command -v openssl >/dev/null 2>&1; then openssl rand -hex 24; else head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'; fi
}
get_env() { awk -v key="$1" 'BEGIN{FS="="} $1==key {sub(/^[^=]*=/, ""); print; exit}' "$ENV_FILE"; }
set_env() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp)"
  awk -v k="$key" -v v="$value" 'BEGIN{FS=OFS="="} $1==k{print k"="v;found=1;next}{print}END{if(!found)print k"="v}' "$ENV_FILE" > "$tmp"
  mv "$tmp" "$ENV_FILE"
}
has_profile() { case ",$(get_env COMPOSE_PROFILES)," in *",$1,"*) return 0;; *) return 1;; esac; }

resolve_frontend_context() {
  local configured candidate path
  configured="$(get_env FRONTEND_CONTEXT)"
  for candidate in "$configured" "../../enjiu-mind-frontend" "../enjiu-mind-frontend" "../frontend" "./frontend" "../../frontend"; do
    [ -n "$candidate" ] || continue
    case "$candidate" in
      [A-Za-z]:[\\/]*) path="$candidate" ;;   # Windows 绝对路径：D:/xxx 或 D:\xxx
      /*) path="$candidate" ;;                # Git Bash 风格绝对路径
      *)  path="${DEPLOY_DIR}/${candidate}" ;;
    esac
    if [ -d "$path" ] && [ -f "$path/Dockerfile" ] && [ -f "$path/package.json" ]; then
      path="$(cd "$path" && pwd)"
      # Docker Desktop 不认 Git Bash 的 /d/... 形式，统一写成 D:/...（正斜杠），
      # 这样既能让 docker 正确解析，也能在 Git Bash 里直接 cd。
      if command -v cygpath >/dev/null 2>&1; then
        path="$(cygpath -m "$path")"
      fi
      set_env FRONTEND_CONTEXT "$path"
      log "前端构建目录：${path}"
      export FRONTEND_CONTEXT="$path"
      return 0
    fi
  done
  return 1
}

if [ ! -f "$ENV_FILE" ]; then cp "$EXAMPLE_FILE" "$ENV_FILE"; fi
while IFS= read -r key; do set_env "$key" "$(gen_secret)"; done < <(grep -E '^[A-Z0-9_]+=__GENERATE__$' "$ENV_FILE" | cut -d= -f1 || true)
DOMAIN="$(get_env DOMAIN)"
case "$DOMAIN" in ""|ai.example.com) set_env DOMAIN "offline.local" ;; esac

if has_profile frontend; then
  resolve_frontend_context || die "找不到前端目录（默认尝试 ../enjiu-mind-frontend、../../enjiu-mind-frontend、./frontend 等）"
fi

mkdir -p "$BUNDLE"

log "拉取基础镜像"
if ! dc pull --ignore-buildable; then
  warn "pull --ignore-buildable 不可用或无镜像可拉取，回退到普通 pull"
#   dc pull || warn "普通 pull 失败，稍后由镜像清单检查确认"
fi

log "构建后端 / 前端镜像"
dc build
if [ "$USE_GPU" -eq 1 ]; then
  log "确认 GPU worker 镜像"
  dc build worker
fi

PROJECT="$(get_env COMPOSE_PROJECT_NAME)"
PROJECT="${PROJECT:-enjiu-mind}"
BACKEND_REF="$(get_env BACKEND_IMAGE):$(get_env IMAGE_TAG)"

# 卷里已经有模型时跳过下载：重跑离线包不必再花时间联网核对。
# 需要强制重新下载时，先 docker volume rm "${PROJECT}_docling-models" "${PROJECT}_funasr-models"。
volume_has_files() {
  MSYS_NO_PATHCONV=1 docker run --rm -v "$1:/data" --entrypoint sh "$BACKEND_REF" \
    -c 'ls -A /data 2>/dev/null' 2>/dev/null | grep -q .
}

log "预下载 docling / FunASR / RapidOCR 模型"
if volume_has_files "${PROJECT}_docling-models" && volume_has_files "${PROJECT}_funasr-models"; then
  log "模型卷已存在，跳过下载"
else
  dc --profile tools run --rm models-init
fi

export_volume() {
  local vol="$1" name
  name="${PROJECT}_${vol}"
  if ! docker volume inspect "$name" >/dev/null 2>&1; then warn "卷 ${name} 不存在，跳过"; return 0; fi
  log "导出模型卷 ${name}"
  # 不要用 -v 让容器直接写宿主机目录：Git Bash（MSYS）会改写 -v 里的路径，
  # 容器内目标目录一旦没挂上，tar 就报 "Cannot open: No such file or directory"。
  # 改为把 tar 流输出到 stdout，由宿主机重定向落盘，Windows / Linux 都稳。
  MSYS_NO_PATHCONV=1 docker run --rm -v "${name}:/data" --entrypoint sh "$BACKEND_REF" \
    -c "tar cf - -C /data ." | gzip -1 -c > "${BUNDLE}/${vol}.tar.gz"
}
export_volume docling-models
export_volume funasr-models

log "整理镜像清单"
IMAGES_FILE="${BUNDLE}/images.txt"
{
  dc config --images
  if [ "$USE_GPU" -eq 1 ]; then echo "$(get_env BACKEND_GPU_IMAGE):$(get_env GPU_IMAGE_TAG)"; fi
} | sort -u > "$IMAGES_FILE"

missing=0
while IFS= read -r image; do
  [ -n "$image" ] || continue
  docker image inspect "$image" >/dev/null 2>&1 || { warn "镜像不存在：$image"; missing=1; }
done < "$IMAGES_FILE"
[ "$missing" -eq 0 ] || die "有镜像未构建/拉取成功，请处理后重试"

log "导出镜像（耗时较长）"
# shellcheck disable=SC2046
docker save $(cat "$IMAGES_FILE") | gzip -1 -c > "${BUNDLE}/images.tar.gz"

BUNDLE_KIND="cpu"
BACKEND_GPU_IMAGE="$(get_env BACKEND_GPU_IMAGE)"
GPU_IMAGE_TAG="$(get_env GPU_IMAGE_TAG)"
TORCH_CUDA_INDEX_URL="$(get_env TORCH_CUDA_INDEX_URL)"
GPU_COUNT="$(get_env GPU_COUNT)"
if [ "$USE_GPU" -eq 1 ]; then
  BUNDLE_KIND="gpu"
  BACKEND_GPU_IMAGE="${BACKEND_GPU_IMAGE:-enjiu/mind-backend-gpu}"
  GPU_IMAGE_TAG="${GPU_IMAGE_TAG:-1.0.0-gpu}"
  TORCH_CUDA_INDEX_URL="${TORCH_CUDA_INDEX_URL:-https://download.pytorch.org/whl/cu126}"
  GPU_COUNT="${GPU_COUNT:-all}"
fi
cat > "${BUNDLE}/manifest.env" <<EOF
BUNDLE_KIND=${BUNDLE_KIND}
IMAGE_TAG=$(get_env IMAGE_TAG)
BACKEND_IMAGE=$(get_env BACKEND_IMAGE)
FRONTEND_IMAGE=$(get_env FRONTEND_IMAGE)
BACKEND_GPU_IMAGE=${BACKEND_GPU_IMAGE}
GPU_IMAGE_TAG=${GPU_IMAGE_TAG}
TORCH_CUDA_INDEX_URL=${TORCH_CUDA_INDEX_URL}
GPU_COUNT=${GPU_COUNT}
EOF

cat > "${BUNDLE}/README.txt" <<'EOF'
恩久智脑 · 学校管理端精简离线部署包

离线服务器上执行：
  cd enjiu-mind-backend
  bash deploy/install.sh --domain=你的域名 --offline-bundle=本目录

如服务器和浏览器访问要求 HTTPS，请先把证书放到 deploy/nginx/certs/fullchain.pem 与 privkey.pem，
或安装时追加 --require-https 确保不会以 HTTP 方式启动。

前提：
- 服务器已安装 Docker 与 Compose v2
- 如完全无外网，模型中心请登记内网可达的 LLM/VLM 接口

包内容：
- images.tar.gz            全部镜像（MySQL / Redis / MinIO / 后端 / 可选前端 / nginx）
- docling-models.tar.gz    文档解析模型
- funasr-models.tar.gz     语音/视频模型
- manifest.env             镜像版本
- SHA256SUMS              校验和
EOF

log "生成校验和"
( cd "$BUNDLE" && sha256sum images.tar.gz docling-models.tar.gz funasr-models.tar.gz manifest.env > SHA256SUMS )
log "完成：${BUNDLE}"
du -sh "${BUNDLE}"/* 2>/dev/null || true
