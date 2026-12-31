#!/usr/bin/env bash
# 学校端增量更新：只传源码 / 构建产物，不重打镜像。
#
# 原理：后端镜像只装 Python 依赖（torch / docling / funasr 约 4.9GB），
#       前端镜像只装 node_modules（约 687MB）；业务代码与构建产物在运行时挂载。
#       所以改代码只需同步十几 MB 的源码，restart 一下容器即可。
#
# 用法（Windows 在 Git Bash 里执行，Linux 直接执行）：
#   bash deploy/update-school.sh backend    后端：传 app/ alembic/ → 迁移 → 重建 api/worker/beat
#   bash deploy/update-school.sh frontend   前端：本地 next build → 传 .next/public → 重建 frontend
#   bash deploy/update-school.sh both       两个都更
#
# 服务器参数可用环境变量覆盖（默认值就是测试环境）：
#   SCHOOL_SSH_HOST      默认 192.168.0.152
#   SCHOOL_REMOTE_SRC    默认 /opt/enjiu-school-src       （对应 .env 的 BACKEND_SOURCE_DIR）
#   SCHOOL_REMOTE_WEB    默认 /opt/enjiu-school-frontend  （对应 .env 的 FRONTEND_CONTEXT）
#   SCHOOL_REMOTE_DEPLOY 默认 /opt/enjiu-mind-deploy      （服务器上 deploy/ 所在目录）
set -euo pipefail

DEPLOY_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${DEPLOY_DIR}/.." && pwd)"
ENV_FILE="${DEPLOY_DIR}/.env"

HOST="${SCHOOL_SSH_HOST:-192.168.0.152}"
SSH_TARGET="root@${HOST}"
REMOTE_SRC="${SCHOOL_REMOTE_SRC:-/opt/enjiu-school-src}"
REMOTE_WEB="${SCHOOL_REMOTE_WEB:-/opt/enjiu-school-frontend}"
REMOTE_DEPLOY="${SCHOOL_REMOTE_DEPLOY:-/opt/enjiu-mind-deploy}"

log() { printf "\n\033[1;34m[update]\033[0m %s\n" "$1"; }
die() { printf "\033[1;31m[update]\033[0m %s\n" "$1" >&2; exit 1; }

get_env() {
  [ -f "$ENV_FILE" ] || return 0
  awk -v key="$1" 'BEGIN{FS="="} $1==key {sub(/^[^=]*=/, ""); print; exit}' "$ENV_FILE"
}

update_backend() {
  log "上传后端源码（app/ alembic/ alembic.ini）→ ${SSH_TARGET}:${REMOTE_SRC}"
  tar czf - -C "$REPO_ROOT" app alembic alembic.ini \
    | ssh "$SSH_TARGET" "mkdir -p '${REMOTE_SRC}' && tar xzf - -C '${REMOTE_SRC}'"

  log "执行数据库迁移（幂等，无新迁移时秒过）"
  ssh "$SSH_TARGET" "cd '${REMOTE_DEPLOY}' && docker compose --profile tools run --rm migrate"

  log "重建 api / worker / beat（代码是挂载的，必须重建容器才会加载新代码）"
  ssh "$SSH_TARGET" "cd '${REMOTE_DEPLOY}' && docker compose up -d --force-recreate --no-deps api worker beat"

  log "后端更新完成"
}

update_frontend() {
  local fe_dir
  fe_dir="$(get_env FRONTEND_CONTEXT)"
  [ -n "$fe_dir" ] || fe_dir="${REPO_ROOT}/../enjiu-mind-frontend"
  [ -f "${fe_dir}/package.json" ] || die "找不到前端目录：${fe_dir}（请在 deploy/.env 里设置 FRONTEND_CONTEXT）"

  log "本地构建前端（API_PROXY_ORIGIN 必须为 http://api:8000，rewrites 在构建期写死）"
  ( cd "$fe_dir" && export API_PROXY_ORIGIN="http://api:8000" && npm run build )

  log "上传构建产物（跳过 .next/cache）→ ${SSH_TARGET}:${REMOTE_WEB}"
  tar czf - -C "$fe_dir" --exclude='.next/cache' .next public \
    | ssh "$SSH_TARGET" "set -e
cd '${REMOTE_DEPLOY}'
docker compose stop frontend >/dev/null 2>&1 || true
mkdir -p '${REMOTE_WEB}'
rm -rf '${REMOTE_WEB}/.next' '${REMOTE_WEB}/public'
tar xzf - -C '${REMOTE_WEB}'
docker compose up -d --force-recreate --no-deps frontend"

  log "前端更新完成"
}

case "${1:-}" in
  backend)  update_backend ;;
  frontend) update_frontend ;;
  both)     update_backend; update_frontend ;;
  *)
    sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
    exit 1
    ;;
esac
