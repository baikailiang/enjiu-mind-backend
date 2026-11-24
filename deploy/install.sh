#!/usr/bin/env bash
#
# 恩久智脑 · 全功能一键部署
#
#   bash deploy/install.sh --domain=ai.example.com
#   bash deploy/install.sh --domain=ai.example.com --prefetch-models
#   bash deploy/install.sh --domain=ai.example.com --no-build   # 镜像仓库模式
#   bash deploy/install.sh --gpu --domain=ai.example.com        # GPU：TEI + FunASR
#   bash deploy/install.sh --domain=ai.example.com --offline-bundle=/opt/enjiu-offline [--verify-bundle]
#
# 它会：
#   1. 检查 Docker / 内存 / 磁盘 / 端口 / 内核参数
#   2. 从 .env.full.example 生成 .env，并生成随机密码
#   3. 构建后端 / 沙箱 / 前端 / agent-engine 镜像（--no-build 时改为 pull）
#   4. 渲染 sandbox.toml 与 nginx 配置
#   5. 启动基础服务并等待健康 → 执行数据库迁移与初始化 → 启动全部服务
#   6. 可选预下载 docling / FunASR / RapidOCR 模型
#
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

for arg in "$@"; do
  case "$arg" in
    --domain=*)        DOMAIN="${arg#*=}" ;;
    --no-build)        DO_BUILD=0 ;;
    --prefetch-models) PREFETCH_MODELS=1 ;;
    --skip-checks)     SKIP_CHECKS=1 ;;
    --offline-bundle=*) OFFLINE_BUNDLE="${arg#*=}"; DO_BUILD=0 ;;
    --verify-bundle)    VERIFY_BUNDLE=1 ;;
    --refresh-models)   REFRESH_MODELS=1 ;;
    --gpu)              USE_GPU=1 ;;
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

log()  { printf "\n\033[1;34m[install]\033[0m %s\n" "$1"; }
warn() { printf "\033[1;33m[install]\033[0m %s\n" "$1"; }
die()  { printf "\033[1;31m[install]\033[0m %s\n" "$1" >&2; exit 1; }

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

import_model_volume() {
  local vol="$1" strict="${2:-0}" archive name project
  archive="${OFFLINE_BUNDLE}/${vol}.tar.gz"
  if [ ! -f "$archive" ]; then
    if [ "$strict" = "1" ]; then
      die "离线包缺少 ${vol}.tar.gz，无法离线启动 ${vol}"
    fi
    warn "离线包缺少 ${vol}.tar.gz，跳过该模型卷"
    return 0
  fi
  project="$(get_env COMPOSE_PROJECT_NAME)"
  project="${project:-enjiu-mind}"
  name="${project}_${vol}"
  docker volume create "$name" >/dev/null
  if [ "$REFRESH_MODELS" -eq 1 ]; then
    docker run --rm --entrypoint tar -v "$name:/data"       -v "${OFFLINE_BUNDLE}:/backup:ro" "$BACKEND_REF"       xzf "/backup/${vol}.tar.gz" -C /data
    log "已覆盖导入模型卷 ${name}"
  elif docker run --rm --entrypoint sh -v "$name:/data" "$BACKEND_REF"       -c '[ -z "$(ls -A /data 2>/dev/null)" ]'; then
    docker run --rm --entrypoint tar -v "$name:/data"       -v "${OFFLINE_BUNDLE}:/backup:ro" "$BACKEND_REF"       xzf "/backup/${vol}.tar.gz" -C /data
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

# ── 1. 前置检查 ────────────────────────────────────────────────────────────
command -v docker >/dev/null 2>&1 || die "未安装 Docker，请先执行：curl -fsSL https://get.docker.com | sh"
docker compose version >/dev/null 2>&1 || die "未安装 Docker Compose v2"

if [ "$USE_GPU" -eq 1 ]; then
  command -v nvidia-smi >/dev/null 2>&1 || die "GPU 模式需要 NVIDIA 驱动（nvidia-smi 不存在）"
  nvidia-smi >/dev/null 2>&1 || die "nvidia-smi 执行失败，请先修复 GPU 驱动"
  docker info --format '{{json .Runtimes}}' 2>/dev/null | grep -qi nvidia     || die "Docker 未配置 NVIDIA runtime，请安装 nvidia-container-toolkit 并重启 Docker"
fi

if [ "$SKIP_CHECKS" -eq 0 ]; then
  log "执行环境检查"
  bash ./preflight.sh || die "环境检查未通过（可用 --skip-checks 跳过，但不建议）"
fi

# ── 2. 生成 .env ──────────────────────────────────────────────────────────
if [ ! -f "$ENV_FILE" ]; then
  [ -f "$EXAMPLE_FILE" ] || die "缺少 $EXAMPLE_FILE"
  cp "$EXAMPLE_FILE" "$ENV_FILE"
  log "已从 .env.full.example 生成 .env"
fi

if [ -n "$DOMAIN" ]; then
  set_env DOMAIN "$DOMAIN"
fi
DOMAIN="$(get_env DOMAIN)"
[ -n "$DOMAIN" ] || die "请在 .env 中设置 DOMAIN，或使用 --domain=你的域名"
case "$DOMAIN" in
  ai.example.com|example.com) die "DOMAIN 仍是示例值，请改成真实域名" ;;
esac

# 每项 __GENERATE__ 单独生成随机值
while IFS= read -r key; do
  set_env "$key" "$(gen_secret)"
done < <(grep -E '^[A-Z0-9_]+=__GENERATE__$' "$ENV_FILE" | cut -d= -f1 || true)

# 必填项检查
if [ "$(get_env LLM_API_KEY)" = "__REQUIRED__" ] || [ -z "$(get_env LLM_API_KEY)" ]; then
  die "请在 .env 中填写 LLM_API_KEY（长期记忆抽取需要；也可改用其他厂商后改 deploy/mem0/config.yaml）"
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
log "模型兜底：LLM_MODEL=$(get_env LLM_MODEL)，MEM0_LLM_MODEL=$(get_env MEM0_LLM_MODEL)"

if [ "$(get_env DSH_REF)" = "main" ] || [ "$(get_env DSH_REF)" = "master" ]; then
  warn "DSH_REF 指向会移动的分支；任务引擎使用 dsh 原生 subagent，建议固定到包含 @deepseek-ai/dsh-subagent 的 tag（默认 dsh-v0.2.2-rc.2）"
fi

HOST_IP="$(get_env OPENSANDBOX_HOST_IP)"
if [ "$HOST_IP" = "__HOST_IP__" ] || [ -z "$HOST_IP" ]; then
  HOST_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
  [ -n "$HOST_IP" ] || die "无法自动获取宿主机 IP，请手工设置 .env 的 OPENSANDBOX_HOST_IP"
  set_env OPENSANDBOX_HOST_IP "$HOST_IP"
fi

chmod 600 "$ENV_FILE"
log ".env 已就绪（权限 600）"

# 项目里几处配置直接用了生产值，这里再兜底一次
set_env APP_ENV "prod"
set_env APP_DEBUG "False"

if [ "$USE_GPU" -eq 1 ]; then
  [ -n "$(get_env BACKEND_GPU_IMAGE)" ] || set_env BACKEND_GPU_IMAGE "enjiu/mind-backend-gpu"
  [ -n "$(get_env GPU_IMAGE_TAG)" ] || set_env GPU_IMAGE_TAG "1.0.0-gpu"
  TEI_GPU_CURRENT="$(get_env TEI_GPU_IMAGE)"
  case "$TEI_GPU_CURRENT" in
    ""|auto|*":gpu-1.8")
      set_env TEI_GPU_IMAGE "$(detect_tei_gpu_image)"
      log "TEI GPU 镜像自动选择：$(get_env TEI_GPU_IMAGE)"
      ;;
  esac
  [ -n "$(get_env TORCH_CUDA_INDEX_URL)" ] || set_env TORCH_CUDA_INDEX_URL "https://download.pytorch.org/whl/cu126"
  [ -n "$(get_env GPU_COUNT)" ] || set_env GPU_COUNT "all"
fi

# ── 3. 渲染配置 ───────────────────────────────────────────────────────────
log "渲染 OpenSandbox / nginx 配置"
SANDBOX_EGRESS_IMAGE_LOCAL="$(get_env SANDBOX_EGRESS_IMAGE)"
SANDBOX_EGRESS_IMAGE_LOCAL="${SANDBOX_EGRESS_IMAGE_LOCAL:-opensandbox/egress:v1.1.0}"
SANDBOX_PUBLISH_HOST_LOCAL="$(get_env SANDBOX_PUBLISH_HOST)"
SANDBOX_PUBLISH_HOST_LOCAL="${SANDBOX_PUBLISH_HOST_LOCAL:-172.17.0.1}"
sed \
  -e "s/__SANDBOX_HOST_IP__/${HOST_IP}/g" \
  -e "s#__SANDBOX_EGRESS_IMAGE__#${SANDBOX_EGRESS_IMAGE_LOCAL}#g" \
  -e "s/__SANDBOX_PUBLISH_HOST__/${SANDBOX_PUBLISH_HOST_LOCAL}/g" \
  sandbox/sandbox.toml.template > sandbox/sandbox.toml

TLS_DIR_LOCAL="$(get_env TLS_DIR)"
TLS_DIR_LOCAL="${TLS_DIR_LOCAL:-./nginx/certs}"
# 运行面后端：默认与 api 相同（不拆分也能用）；拆分布署时设为 runtime-api:8000
RUNTIME_UPSTREAM_LOCAL="$(get_env RUNTIME_UPSTREAM)"
RUNTIME_UPSTREAM_LOCAL="${RUNTIME_UPSTREAM_LOCAL:-api:8000}"
mkdir -p nginx "$TLS_DIR_LOCAL"
if [ -f "${TLS_DIR_LOCAL}/fullchain.pem" ] && [ -f "${TLS_DIR_LOCAL}/privkey.pem" ]; then
  sed -e "s/__DOMAIN__/${DOMAIN}/g" \
      -e "s/__RUNTIME_UPSTREAM__/${RUNTIME_UPSTREAM_LOCAL}/g" \
      nginx/https.conf.template > nginx/default.conf
  set_env CORS_ORIGINS "https://${DOMAIN}"
  log "检测到证书，使用 HTTPS 配置"
else
  sed -e "s/__DOMAIN__/${DOMAIN}/g" \
      -e "s/__RUNTIME_UPSTREAM__/${RUNTIME_UPSTREAM_LOCAL}/g" \
      nginx/http.conf.template > nginx/default.conf
  set_env CORS_ORIGINS "http://${DOMAIN}"
  warn "未检测到 ${TLS_DIR_LOCAL}/fullchain.pem 与 privkey.pem，本次使用 HTTP（可后续补证书并重启 nginx）"
fi

log "渲染 mem0 配置"
render_file mem0/config.yaml.template mem0/config.yaml   "__LLM_API_KEY__=$(get_env LLM_API_KEY)"   "__LLM_BASE_URL__=$(get_env LLM_BASE_URL)"   "__MEM0_LLM_MODEL__=$(get_env MEM0_LLM_MODEL)"   "__MEM0_EMBED_MODEL__=$(get_env MEM0_EMBED_MODEL)"   "__MEM0_EMBED_BASE__=$(get_env MEM0_EMBED_BASE)"   "__MEM0_EMBED_API_KEY__=$(get_env MEM0_EMBED_API_KEY)"   "__MEM0_COLLECTION__=$(get_env MEM0_COLLECTION)"

# ── 4. 检查源码目录（仅本地构建需要；镜像仓库/离线模式不需要源码）──────
if [ "$DO_BUILD" -eq 1 ] && [ -z "$OFFLINE_BUNDLE" ] && has_profile frontend; then
  FRONTEND_CONTEXT="$(get_env FRONTEND_CONTEXT)"
  FRONTEND_CONTEXT="${FRONTEND_CONTEXT:-../../enjiu-mind-frontend}"
  [ -d "${DEPLOY_DIR}/${FRONTEND_CONTEXT}" ] || die "找不到前端目录：${DEPLOY_DIR}/${FRONTEND_CONTEXT}；请把前端仓库放在后端同级目录，或修改 .env 的 FRONTEND_CONTEXT"
fi
if [ "$DO_BUILD" -eq 1 ] && [ -z "$OFFLINE_BUNDLE" ] && has_profile memory; then
  AGENT_CONTEXT="$(get_env AGENT_ENGINE_CONTEXT)"
  AGENT_CONTEXT="${AGENT_CONTEXT:-../../agent-engine}"
  [ -d "${DEPLOY_DIR}/${AGENT_CONTEXT}" ] || die "找不到 agent-engine 目录：${DEPLOY_DIR}/${AGENT_CONTEXT}；请放在后端同级目录，或修改 AGENT_ENGINE_CONTEXT"
fi

# ── 4.5 离线包：加载镜像、导入模型卷 ─────────────────────────────────────
COMPOSE_PULL_ARGS=""
if [ -n "$OFFLINE_BUNDLE" ]; then
  OFFLINE_BUNDLE="$(cd "$OFFLINE_BUNDLE" 2>/dev/null && pwd)" || die "离线包目录不存在：${OFFLINE_BUNDLE}"
  [ -f "${OFFLINE_BUNDLE}/images.tar.gz" ] || die "离线包缺少 images.tar.gz"
  if [ -f "${OFFLINE_BUNDLE}/manifest.env" ]; then
    while IFS='=' read -r key value; do
      case "$key" in
        IMAGE_TAG|BACKEND_IMAGE|FRONTEND_IMAGE|AGENT_ENGINE_IMAGE|SANDBOX_RUNTIME_IMAGE|BACKEND_GPU_IMAGE|GPU_IMAGE_TAG|TEI_GPU_IMAGE|TORCH_CUDA_INDEX_URL|GPU_COUNT)
          [ -n "${value:-}" ] && set_env "$key" "$value" ;;
      esac
    done < "${OFFLINE_BUNDLE}/manifest.env"
    SANDBOX_TAG="$(get_env SANDBOX_RUNTIME_IMAGE)"
    [ -n "$SANDBOX_TAG" ] && set_env OPENSANDBOX_IMAGE "$SANDBOX_TAG"
    BUNDLE_KIND="$(awk -F= '$1=="BUNDLE_KIND"{print $2; exit}' "${OFFLINE_BUNDLE}/manifest.env")"
    if [ "${BUNDLE_KIND:-}" = "gpu" ] && [ "$USE_GPU" -eq 0 ]; then
      die "这是 GPU 离线包，请加 --gpu 安装"
    fi
    if [ "${BUNDLE_KIND:-}" = "cpu" ] && [ "$USE_GPU" -eq 1 ]; then
      die "这是 CPU 离线包，请用 offline-prepare.sh --gpu 重新制作 GPU 包"
    fi
  fi
  BACKEND_REF="$(get_env BACKEND_IMAGE):$(get_env IMAGE_TAG)"
  if [ "$VERIFY_BUNDLE" -eq 1 ] && [ -f "${OFFLINE_BUNDLE}/SHA256SUMS" ]; then
    log "校验离线包完整性"
    ( cd "$OFFLINE_BUNDLE" && sha256sum -c SHA256SUMS )
  fi
  log "离线模式：加载镜像包 ${OFFLINE_BUNDLE}/images.tar.gz（体积较大，请耐心等待）"
  docker load -i "${OFFLINE_BUNDLE}/images.tar.gz"
  if [ "$USE_GPU" -eq 1 ]; then
    docker image inspect "$(get_env BACKEND_GPU_IMAGE):$(get_env GPU_IMAGE_TAG)" >/dev/null 2>&1       || die "离线包不含 GPU worker 镜像，请用 offline-prepare.sh --gpu 重新制作"
    docker image inspect "$(get_env TEI_GPU_IMAGE)" >/dev/null 2>&1       || die "离线包不含 TEI GPU 镜像，请用 offline-prepare.sh --gpu 重新制作"
  fi
  import_model_volume docling-models
  import_model_volume funasr-models
  if has_profile vector; then import_model_volume tei-data 1; fi
  COMPOSE_PULL_ARGS="--pull never"
fi

# ── 5. 构建或拉取镜像 ─────────────────────────────────────────────────────
if [ -n "$OFFLINE_BUNDLE" ]; then
  log "离线模式：使用已加载镜像，跳过构建与拉取"
elif [ "$DO_BUILD" -eq 1 ]; then
  if has_profile sandbox; then
    SANDBOX_TAG="$(get_env SANDBOX_RUNTIME_IMAGE)"
    SANDBOX_TAG="${SANDBOX_TAG:-enjiu-sandbox-runtime:1}"
    log "构建沙箱运行时镜像 ${SANDBOX_TAG}"
    docker build -f sandbox/Dockerfile -t "$SANDBOX_TAG" sandbox
    log "预拉取 OpenSandbox execd / egress 镜像"
    docker pull opensandbox/execd:v1.1.0 || warn "execd 镜像拉取失败，首次创建沙箱时会重试"
    docker pull "${SANDBOX_EGRESS_IMAGE_LOCAL:-opensandbox/egress:v1.1.0}" || warn "egress 镜像拉取失败，带 networkPolicy 的沙箱创建会失败"
  fi

  log "构建后端镜像（API / worker / beat / 渠道共用）"
  docker compose build api
  if [ "$USE_GPU" -eq 1 ]; then
    log "构建 GPU worker 镜像（CUDA 版 torch，用于 FunASR）"
    docker compose build worker
  fi

  if has_profile frontend; then
    log "构建前端镜像"
    docker compose build frontend
  fi
  if has_profile memory; then
    log "构建 agent-engine 镜像"
    docker compose build agent-engine
  fi
else
  log "跳过构建，拉取镜像"
  docker compose pull
  if has_profile sandbox; then
    SANDBOX_TAG="$(get_env SANDBOX_RUNTIME_IMAGE)"
    SANDBOX_TAG="${SANDBOX_TAG:-enjiu-sandbox-runtime:1}"
    docker pull "$SANDBOX_TAG" || die "拉取沙箱运行时镜像失败：$SANDBOX_TAG"
    docker pull opensandbox/execd:v1.1.0 || warn "execd 镜像拉取失败，首次创建沙箱时会重试"
    docker pull "${SANDBOX_EGRESS_IMAGE_LOCAL:-opensandbox/egress:v1.1.0}" || warn "egress 镜像拉取失败，带 networkPolicy 的沙箱创建会失败"
  fi
fi

# ── 6. 启动基础服务 ──────────────────────────────────────────────────────
log "启动基础服务"
INFRA_SERVICES="mysql redis"
if has_profile storage; then INFRA_SERVICES="$INFRA_SERVICES minio"; fi
if has_profile vector; then INFRA_SERVICES="$INFRA_SERVICES etcd"; fi
# shellcheck disable=SC2086
docker compose up -d $COMPOSE_PULL_ARGS $INFRA_SERVICES

wait_healthy() {
  local service="$1" timeout="${2:-300}" elapsed=0 status
  while [ "$elapsed" -lt "$timeout" ]; do
    status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
      "$(docker compose ps -q "$service" 2>/dev/null | head -n1)" 2>/dev/null || true)"
    case "$status" in
      healthy|running) [ "$status" = "healthy" ] && return 0 ;;
    esac
    sleep 3
    elapsed=$((elapsed + 3))
  done
  warn "等待 ${service} 健康超时；请用 docker compose logs ${service} 检查"
  return 1
}

wait_healthy mysql 300 || die "MySQL 未就绪，已停止部署"
wait_healthy redis 120 || die "Redis 未就绪，已停止部署"
if has_profile storage; then wait_healthy minio 180 || die "MinIO 未就绪，已停止部署"; fi
if has_profile vector; then
  wait_healthy etcd 120 || die "etcd 未就绪，已停止部署"
  # 先把 TEI 拉起来：联网模式会下载 bge-m3，离线模式直接加载预置模型
  docker compose up -d $COMPOSE_PULL_ARGS tei
fi

# ── 7. 数据库迁移与初始化 ─────────────────────────────────────────────────
log "执行数据库迁移与初始化（幂等）"
docker compose --profile tools run --rm migrate

# ── 8. 启动全部服务 ──────────────────────────────────────────────────────
log "启动全部服务"
docker compose up -d $COMPOSE_PULL_ARGS

log "等待 API 就绪"
wait_healthy api 240 || { docker compose logs --tail=100 api || true; die "API 未就绪，已停止部署"; }

if has_profile vector; then
  log "等待 Milvus（首次启动较慢）"
  wait_healthy milvus 420 || warn "Milvus 尚未就绪，可稍后执行 docker compose logs milvus 查看"
  if [ -n "$OFFLINE_BUNDLE" ]; then
    log "等待 TEI 加载离线包中的 bge-m3"
  else
    log "等待 TEI 下载并加载 bge-m3（首次约 2.2GB）"
  fi
  wait_healthy tei 900 || warn "TEI 尚未就绪，首次向量化前请确认模型已下载完成"
fi
if has_profile graph; then
  log "等待 Neo4j"
  wait_healthy neo4j 240 || warn "Neo4j 尚未就绪，可稍后查看日志"
fi
if has_profile memory; then
  log "等待 agent-engine"
  wait_healthy agent-engine 180 || warn "agent-engine 尚未就绪，长期记忆暂不可用"
fi
if has_profile sandbox; then
  log "等待 OpenSandbox"
  wait_healthy opensandbox-server 120 || warn "OpenSandbox 尚未就绪，code 节点暂不可用"
fi

if [ "$PREFETCH_MODELS" -eq 1 ]; then
  if [ -n "$OFFLINE_BUNDLE" ]; then
    warn "离线模式已随包导入模型，跳过预下载"
  else
    log "预下载 docling / FunASR / RapidOCR 模型（耗时较长）"
    docker compose --profile tools run --rm models-init || warn "模型预下载未完全成功，首次使用时还会重试"
  fi
fi

# ── 9. 输出结果 ──────────────────────────────────────────────────────────
ADMIN_USER="$(get_env FIRST_SUPERUSER_USERNAME)"
ADMIN_PASS="$(get_env FIRST_SUPERUSER_PASSWORD)"
SCHEME="http"
if [ -f "${TLS_DIR_LOCAL}/fullchain.pem" ]; then SCHEME="https"; fi
if [ "$USE_GPU" -eq 1 ]; then
  GPU_NOTE="TEI(bge-m3) + FunASR"
else
  GPU_NOTE="未启用（CPU 模式）"
fi

cat <<EOF

============================================================================
部署完成

  访问地址：${SCHEME}://${DOMAIN}
  API 地址：${SCHEME}://${DOMAIN}/api/v1
  管理员：  ${ADMIN_USER} / ${ADMIN_PASS}
  GPU：     ${GPU_NOTE}

查看状态： docker compose ps
查看日志： docker compose logs -f api
迁移命令： docker compose --profile tools run --rm migrate
预下载模型：docker compose --profile tools run --rm models-init

首次登录后还需要在界面完成：
  1) 模型中心 → 向量模型：新增本地部署 bge-m3
     API Base: http://tei:80/v1   维度: 1024   设为默认
  2) 模型中心 → 深度思考 / 视觉理解：登记模型与 Key
  3) 知识库导入一篇文档，确认检索正常
  4) 需要时配置钉钉/飞书/企微渠道与公网回调
============================================================================

EOF
