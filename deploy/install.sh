#!/usr/bin/env bash
# 恩久智脑 · 学校管理端精简部署
#
#   bash deploy/install.sh --domain=ai.example.com
#   bash deploy/install.sh --domain=ai.example.com --require-https
#   bash deploy/install.sh --domain=ai.example.com --prefetch-models
#   bash deploy/install.sh --domain=ai.example.com --no-build
#   bash deploy/install.sh --gpu --domain=ai.example.com
#   bash deploy/install.sh --domain=ai.example.com --offline-bundle=/opt/enjiu-offline
#   bash deploy/install.sh --render-only
set -euo pipefail

SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
cd "$(dirname "$0")"
DEPLOY_DIR="$(pwd)"
ENV_FILE="${DEPLOY_DIR}/.env"
EXAMPLE_FILE="${DEPLOY_DIR}/.env.full.example"

DOMAIN=""
DO_BUILD=1
PREFETCH_MODELS=0
SKIP_CHECKS=0
OFFLINE_BUNDLE=""
VERIFY_BUNDLE=0
REFRESH_MODELS=0
USE_GPU=0
REQUIRE_HTTPS=0
RENDER_ONLY=0

for arg in "$@"; do
  case "$arg" in
    --domain=*)         DOMAIN="${arg#*=}" ;;
    --no-build)         DO_BUILD=0 ;;
    --prefetch-models)  PREFETCH_MODELS=1 ;;
    --skip-checks)      SKIP_CHECKS=1 ;;
    --offline-bundle=*) OFFLINE_BUNDLE="${arg#*=}"; DO_BUILD=0 ;;
    --verify-bundle)    VERIFY_BUNDLE=1 ;;
    --refresh-models)   REFRESH_MODELS=1 ;;
    --gpu)              USE_GPU=1 ;;
    --require-https)    REQUIRE_HTTPS=1 ;;
    --render-only)      RENDER_ONLY=1 ;;
    -h|--help)
      sed -n '2,11p' "$SELF" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "未知参数：$arg（用 --help 查看用法）" >&2; exit 1 ;;
  esac
done

log()  { printf "\n\033[1;34m[install]\033[0m %s\n" "$1"; }
warn() { printf "\033[1;33m[install]\033[0m %s\n" "$1"; }
die()  { printf "\033[1;31m[install]\033[0m %s\n" "$1" >&2; exit 1; }

COMPOSE_ARGS=(-f docker-compose.yml)
if [ "$USE_GPU" -eq 1 ]; then
  COMPOSE_ARGS+=(-f docker-compose.gpu.yml)
fi
dc() { docker compose "${COMPOSE_ARGS[@]}" "$@"; }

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

import_model_volume() {
  local vol="$1" archive name project
  archive="${OFFLINE_BUNDLE}/${vol}.tar.gz"
  if [ ! -f "$archive" ]; then
    warn "离线包缺少 ${vol}.tar.gz，跳过该模型卷"
    return 0
  fi
  project="$(get_env COMPOSE_PROJECT_NAME)"
  project="${project:-enjiu-mind}"
  name="${project}_${vol}"
  docker volume create "$name" >/dev/null
  if [ "$REFRESH_MODELS" -eq 1 ] || docker run --rm --entrypoint sh -v "$name:/data" "$BACKEND_REF" -c '[ -z "$(ls -A /data 2>/dev/null)" ]'; then
    docker run --rm --entrypoint tar -v "$name:/data" -v "${OFFLINE_BUNDLE}:/backup:ro" "$BACKEND_REF" xzf "/backup/${vol}.tar.gz" -C /data
    log "已导入模型卷 ${name}"
  else
    warn "卷 ${name} 已有数据，跳过导入（需要更新模型时加 --refresh-models）"
  fi
}

has_profile() {
  case ",$(get_env COMPOSE_PROFILES)," in
    *",$1,"*) return 0 ;;
    *) return 1 ;;
  esac
}

wait_healthy() {
  local service="$1" timeout="${2:-300}" elapsed=0 status
  while [ "$elapsed" -lt "$timeout" ]; do
    status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
      "$(dc ps -q "$service" 2>/dev/null | head -n1)" 2>/dev/null || true)"
    if [ "$status" = "healthy" ]; then return 0; fi
    sleep 3
    elapsed=$((elapsed + 3))
  done
  warn "等待 ${service} 健康超时；请用 docker compose logs ${service} 检查"
  return 1
}

resolve_frontend_context() {
  local configured candidate path
  configured="$(get_env FRONTEND_CONTEXT)"
  for candidate in "$configured" "../../enjiu-mind-frontend" "../enjiu-mind-frontend" "../frontend" "./frontend" "../../frontend"; do
    [ -n "$candidate" ] || continue
    case "$candidate" in
      /*) path="$candidate" ;;
      *)  path="${DEPLOY_DIR}/${candidate}" ;;
    esac
    if [ -d "$path" ] && [ -f "$path/Dockerfile" ] && [ -f "$path/package.json" ]; then
      path="$(cd "$path" && pwd)"
      if [ "${configured:-}" != "$path" ]; then
        set_env FRONTEND_CONTEXT "$path"
      fi
      log "前端构建目录：${path}"
      export FRONTEND_CONTEXT="$path"
      return 0
    fi
  done
  return 1
}

verify_web_entry() {
  local scheme="$1" http_port https_port web_url api_url
  http_port="$(get_env HTTP_PORT)"; http_port="${http_port:-80}"
  https_port="$(get_env HTTPS_PORT)"; https_port="${https_port:-443}"
  if [ "$scheme" = "https" ]; then
    web_url="https://${DOMAIN}:${https_port}/"
    api_url="https://${DOMAIN}:${https_port}/api/v1/desktop-auth/health"
    log "访问检查：${web_url}"
    curl -kfsS --max-time 20 --resolve "${DOMAIN}:${https_port}:127.0.0.1" "$web_url" >/dev/null || return 1
    curl -kfsS --max-time 20 --resolve "${DOMAIN}:${https_port}:127.0.0.1" "$api_url" >/dev/null || return 1
  else
    web_url="http://127.0.0.1:${http_port}/"
    api_url="http://127.0.0.1:${http_port}/api/v1/desktop-auth/health"
    log "访问检查：${web_url}（Host: ${DOMAIN}）"
    curl -fsS --max-time 20 -H "Host: ${DOMAIN}" "$web_url" >/dev/null || return 1
    curl -fsS --max-time 20 -H "Host: ${DOMAIN}" "$api_url" >/dev/null || return 1
  fi
  return 0
}

# 1. 前置检查
command -v docker >/dev/null 2>&1 || die "未安装 Docker，请先执行：curl -fsSL https://get.docker.com | sh"
docker compose version >/dev/null 2>&1 || die "未安装 Docker Compose v2"
docker info >/dev/null 2>&1 || die "Docker 守护进程未启动或无权限访问，请检查 docker 服务"

if [ "$USE_GPU" -eq 1 ]; then
  command -v nvidia-smi >/dev/null 2>&1 || die "GPU 模式需要 NVIDIA 驱动（nvidia-smi 不存在）"
  nvidia-smi >/dev/null 2>&1 || die "nvidia-smi 执行失败，请先修复 GPU 驱动"
  docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -qi nvidia || die "Docker 未配置 NVIDIA runtime，请安装 nvidia-container-toolkit 并重启 Docker"
fi

if [ "$RENDER_ONLY" -eq 0 ] && [ "$SKIP_CHECKS" -eq 0 ]; then
  log "执行环境检查"
  bash ./preflight.sh || die "环境检查未通过（可用 --skip-checks 跳过，但不建议）"
fi

# 2. 生成 .env
if [ ! -f "$ENV_FILE" ]; then
  [ -f "$EXAMPLE_FILE" ] || die "缺少 $EXAMPLE_FILE"
  cp "$EXAMPLE_FILE" "$ENV_FILE"
  log "已从 .env.full.example 生成 .env"
elif [ "$RENDER_ONLY" -eq 1 ]; then
  log "复用已有 .env，仅重新渲染配置"
fi
if [ -n "$DOMAIN" ]; then
  set_env DOMAIN "$DOMAIN"
fi
DOMAIN="$(get_env DOMAIN)"
[ -n "$DOMAIN" ] || die "请在 .env 中设置 DOMAIN，或使用 --domain=你的域名"
case "$DOMAIN" in
  ai.example.com|example.com) die "DOMAIN 仍是示例值，请改成真实域名" ;;
esac

while IFS= read -r key; do
  set_env "$key" "$(gen_secret)"
done < <(grep -E '^[A-Z0-9_]+=__GENERATE__$' "$ENV_FILE" | cut -d= -f1 || true)

if [ "$USE_GPU" -eq 1 ]; then
  [ -n "$(get_env BACKEND_GPU_IMAGE)" ] || set_env BACKEND_GPU_IMAGE "enjiu/mind-backend-gpu"
  [ -n "$(get_env GPU_IMAGE_TAG)" ] || set_env GPU_IMAGE_TAG "1.0.0-gpu"
  [ -n "$(get_env TORCH_CUDA_INDEX_URL)" ] || set_env TORCH_CUDA_INDEX_URL "https://download.pytorch.org/whl/cu126"
  [ -n "$(get_env GPU_COUNT)" ] || set_env GPU_COUNT "all"
fi

# 3. 渲染 nginx 配置、准备静态目录与学校配置目录
TLS_DIR_LOCAL="$(get_env TLS_DIR)"
TLS_DIR_LOCAL="${TLS_DIR_LOCAL:-./nginx/certs}"
RUNTIME_UPSTREAM_LOCAL="$(get_env RUNTIME_UPSTREAM)"
RUNTIME_UPSTREAM_LOCAL="${RUNTIME_UPSTREAM_LOCAL:-api:8000}"
mkdir -p nginx "$TLS_DIR_LOCAL" data data/packages data/updates
CERT_FILE="${TLS_DIR_LOCAL}/fullchain.pem"
KEY_FILE="${TLS_DIR_LOCAL}/privkey.pem"
HAS_CERT=0
if [ -s "$CERT_FILE" ] && [ -s "$KEY_FILE" ]; then
  if command -v openssl >/dev/null 2>&1; then
    openssl x509 -in "$CERT_FILE" -noout -checkend 0 >/dev/null 2>&1 || die "HTTPS 证书已过期：${CERT_FILE}"
    if ! openssl x509 -in "$CERT_FILE" -noout -checkhost "$DOMAIN" >/dev/null 2>&1; then
      warn "HTTPS 证书域名与 ${DOMAIN} 可能不匹配，请检查 ${CERT_FILE} 的 SAN"
    fi
  fi
  HAS_CERT=1
fi
if [ "$REQUIRE_HTTPS" -eq 1 ] && [ "$HAS_CERT" -eq 0 ]; then
  die "已指定 --require-https，但未找到有效证书：${CERT_FILE} / ${KEY_FILE}。请先放置证书后重试。"
fi
if [ "$HAS_CERT" -eq 1 ]; then
  sed -e "s/__DOMAIN__/${DOMAIN}/g" -e "s/__RUNTIME_UPSTREAM__/${RUNTIME_UPSTREAM_LOCAL}/g" \
    nginx/https.conf.template > nginx/default.conf
  set_env CORS_ORIGINS "https://${DOMAIN}"
  log "检测到有效证书，使用 HTTPS 配置"
else
  sed -e "s/__DOMAIN__/${DOMAIN}/g" -e "s/__RUNTIME_UPSTREAM__/${RUNTIME_UPSTREAM_LOCAL}/g" \
    nginx/http.conf.template > nginx/default.conf
  set_env CORS_ORIGINS "http://${DOMAIN}"
  warn "未检测到 ${CERT_FILE} 与 ${KEY_FILE}，本次使用 HTTP"
  warn "桌面端生产接入要求 HTTPS；正式使用桌面端前请放置证书，或重新执行：bash deploy/install.sh --require-https --domain=${DOMAIN}"
fi
chmod 600 "$ENV_FILE"
set_env APP_ENV "prod"
set_env APP_DEBUG "False"

if [ "$RENDER_ONLY" -eq 1 ]; then
  if [ -n "$(dc ps -q nginx 2>/dev/null || true)" ]; then
    log "重启 nginx 使配置生效"
    dc restart nginx
  else
    log "nginx 尚未启动，配置已渲染完成"
  fi
  log "配置渲染完成（$([ "$HAS_CERT" -eq 1 ] && echo HTTPS || echo HTTP)）"
  exit 0
fi

# 4. 检查源码与离线包
if [ "$DO_BUILD" -eq 1 ] && [ -z "$OFFLINE_BUNDLE" ] && has_profile frontend; then
  resolve_frontend_context || die "找不到前端目录（默认尝试 ../enjiu-mind-frontend、../../enjiu-mind-frontend、./frontend 等）；请把前端仓库放在后端同级目录，或修改 .env 的 FRONTEND_CONTEXT"
fi

COMPOSE_PULL_ARGS=""
if [ -n "$OFFLINE_BUNDLE" ]; then
  OFFLINE_BUNDLE="$(cd "$OFFLINE_BUNDLE" 2>/dev/null && pwd)" || die "离线包目录不存在：${OFFLINE_BUNDLE}"
  [ -f "${OFFLINE_BUNDLE}/images.tar.gz" ] || die "离线包缺少 images.tar.gz"
  if [ -f "${OFFLINE_BUNDLE}/manifest.env" ]; then
    while IFS='=' read -r key value; do
      case "$key" in
        IMAGE_TAG|BACKEND_IMAGE|FRONTEND_IMAGE|BACKEND_GPU_IMAGE|GPU_IMAGE_TAG|TORCH_CUDA_INDEX_URL|GPU_COUNT)
          [ -n "${value:-}" ] && set_env "$key" "$value" ;;
      esac
    done < "${OFFLINE_BUNDLE}/manifest.env"
    BUNDLE_KIND="$(awk -F= '$1=="BUNDLE_KIND"{print $2; exit}' "${OFFLINE_BUNDLE}/manifest.env")"
    if [ "${BUNDLE_KIND:-}" = "gpu" ] && [ "$USE_GPU" -eq 0 ]; then die "这是 GPU 离线包，请加 --gpu 安装"; fi
    if [ "${BUNDLE_KIND:-}" = "cpu" ] && [ "$USE_GPU" -eq 1 ]; then die "这是 CPU 离线包，请用 offline-prepare.sh --gpu 重新制作 GPU 包"; fi
  fi
  BACKEND_REF="$(get_env BACKEND_IMAGE):$(get_env IMAGE_TAG)"
  if [ "$VERIFY_BUNDLE" -eq 1 ] && [ -f "${OFFLINE_BUNDLE}/SHA256SUMS" ]; then
    log "校验离线包完整性"
    ( cd "$OFFLINE_BUNDLE" && sha256sum -c SHA256SUMS )
  fi
  log "离线模式：加载镜像包"
  docker load -i "${OFFLINE_BUNDLE}/images.tar.gz"
  if [ "$USE_GPU" -eq 1 ]; then
    docker image inspect "$(get_env BACKEND_GPU_IMAGE):$(get_env GPU_IMAGE_TAG)" >/dev/null 2>&1 || die "离线包不含 GPU worker 镜像"
  fi
  import_model_volume docling-models
  import_model_volume funasr-models
  COMPOSE_PULL_ARGS="--pull never"
elif [ "$DO_BUILD" -eq 1 ]; then
  log "构建后端镜像（API / worker / beat）"
  dc build api
  if [ "$USE_GPU" -eq 1 ]; then
    log "构建 GPU worker 镜像（CUDA 版 torch，用于 FunASR）"
    dc build worker
  fi
  if has_profile frontend; then
    log "构建前端镜像"
    dc build frontend
  fi
else
  log "跳过构建，拉取镜像"
  dc pull
fi

# 5. 启动基础服务、迁移初始化、启动全部服务
log "启动基础服务"
# shellcheck disable=SC2086
dc up -d $COMPOSE_PULL_ARGS mysql redis minio
wait_healthy mysql 300 || die "MySQL 未就绪，已停止部署"
wait_healthy redis 120 || die "Redis 未就绪，已停止部署"
wait_healthy minio 180 || die "MinIO 未就绪，已停止部署"

log "执行数据库迁移与初始化（幂等）"
dc --profile tools run --rm migrate

log "启动全部服务（init 服务会再次确认迁移与初始化）"
# shellcheck disable=SC2086
if ! dc up -d $COMPOSE_PULL_ARGS; then
  dc logs --tail=120 init api 2>/dev/null || true
  die "服务启动失败，请查看上面的 init/api 日志"
fi
wait_healthy api 300 || { dc logs --tail=120 init api 2>/dev/null || true; die "API 未就绪，已停止部署"; }
if has_profile frontend; then
  wait_healthy frontend 180 || { dc logs --tail=120 frontend 2>/dev/null || true; die "前端未就绪，已停止部署"; }
fi
if has_profile proxy; then
  if command -v curl >/dev/null 2>&1; then
    if ! verify_web_entry "$([ "$HAS_CERT" -eq 1 ] && echo https || echo http)"; then
      dc logs --tail=120 nginx frontend api 2>/dev/null || true
      die "对外访问检查未通过（Nginx / 前端 / API），已打印日志"
    fi
    log "对外访问检查通过"
  else
    warn "宿主机未安装 curl，跳过对外访问检查；请手动打开站点确认"
  fi
fi

if [ "$PREFETCH_MODELS" -eq 1 ] && [ -z "$OFFLINE_BUNDLE" ]; then
  log "预下载 docling / FunASR / RapidOCR 模型（可选，耗时较长）"
  dc --profile tools run --rm models-init || warn "模型预下载未完全成功，首次导入时还会重试"
fi

ADMIN_USER="$(get_env INITIAL_ADMIN_USERNAME)"
ADMIN_PASS="$(get_env INITIAL_ADMIN_PASSWORD)"
SCHEME="http"
if [ "$HAS_CERT" -eq 1 ]; then SCHEME="https"; fi
cat <<EOF

============================================================================
部署完成

  访问地址：${SCHEME}://${DOMAIN}
  API 地址：${SCHEME}://${DOMAIN}/api/v1
  管理员：  ${ADMIN_USER} / ${ADMIN_PASS}

  学校桌面配置： 将企业端下载的 school-config.json 放到 deploy/data/school-config.json
  安装包静态目录：${DEPLOY_DIR}/data/packages  →  ${SCHEME}://${DOMAIN}/steplume/packages/
  更新包静态目录：${DEPLOY_DIR}/data/updates   →  ${SCHEME}://${DOMAIN}/steplume/updates/

查看状态： docker compose ps
查看日志： docker compose logs -f api
迁移命令： docker compose --profile tools run --rm migrate
预下载模型：docker compose --profile tools run --rm models-init

说明：
  - 直接 docker compose up -d 也会先运行 init 服务完成数据库迁移与初始化。
  - 模型在「学校管理端 → 模型」登记并配置，不再依赖外部 agent-engine / Mem0 / Milvus / Neo4j。
  - 资料库文档、解析产物、专家/技能/连接器包存储在 MinIO（数据卷 minio-data，桶 enjiu-knowledge）；文档解析模型缓存位于 docling-models / funasr-models 卷。
============================================================================

EOF
