#!/bin/sh
# 容器统一入口：等待依赖 -> 降权 -> 按角色启动。
# 角色通过第一个参数指定：api / worker / beat / migrate / channel-* / models / shell
set -e

ROLE="${1:-api}"
shift || true

DB_WAIT_SECONDS="${DB_WAIT_SECONDS:-180}"
export DB_WAIT_SECONDS

wait_for_mysql() {
  echo "[entrypoint] 等待 MySQL ${MYSQL_HOST:-mysql}:${MYSQL_PORT:-3306} ..."
  python - <<'PY'
import os
import time

import pymysql

host = os.getenv("MYSQL_HOST", "mysql")
port = int(os.getenv("MYSQL_PORT", "3306"))
user = os.getenv("MYSQL_USER", "root")
password = os.getenv("MYSQL_PASSWORD", "")
database = os.getenv("MYSQL_DB", "enjiu_mind")
deadline = time.time() + int(os.getenv("DB_WAIT_SECONDS", "180"))
last_error = None
while time.time() < deadline:
    try:
        conn = pymysql.connect(
            host=host, port=port, user=user, password=password,
            database=database, connect_timeout=3,
        )
        conn.close()
        print("[entrypoint] MySQL 已就绪")
        raise SystemExit(0)
    except Exception as exc:  # noqa: BLE001
        last_error = exc
        time.sleep(2)
raise SystemExit(f"[entrypoint] MySQL 等待超时：{last_error}")
PY
}

wait_for_redis() {
  echo "[entrypoint] 等待 Redis ${REDIS_HOST:-redis}:${REDIS_PORT:-6379} ..."
  python - <<'PY'
import os
import time

import redis

deadline = time.time() + int(os.getenv("DB_WAIT_SECONDS", "180"))
last_error = None
while time.time() < deadline:
    try:
        client = redis.Redis(
            host=os.getenv("REDIS_HOST", "redis"),
            port=int(os.getenv("REDIS_PORT", "6379")),
            password=os.getenv("REDIS_PASSWORD") or None,
            socket_connect_timeout=3,
        )
        client.ping()
        print("[entrypoint] Redis 已就绪")
        raise SystemExit(0)
    except Exception as exc:  # noqa: BLE001
        last_error = exc
        time.sleep(2)
raise SystemExit(f"[entrypoint] Redis 等待超时：{last_error}")
PY
}

prepare_dirs() {
  if [ "$(id -u)" = "0" ]; then
    mkdir -p /app/uploads /app/parsed /app/.cache /app/global_workspace \
             /data/docling_models /data/funasr_models
    # 只改顶层目录，避免每次启动都递归遍历几十 GB 的模型缓存
    chown appuser:appuser /app/uploads /app/parsed /app/.cache \
      /app/global_workspace /data/docling_models /data/funasr_models 2>/dev/null || true
  fi
}

as_appuser() {
  if [ "$(id -u)" = "0" ]; then
    exec gosu appuser "$@"
  fi
  exec "$@"
}

run_migrations() {
  echo "[entrypoint] 执行数据库迁移 ..."
  alembic upgrade head
  echo "[entrypoint] 初始化基础数据/超管 ..."
  python -m app.db.init_db
}

case "$ROLE" in
  migrate)
    wait_for_mysql
    run_migrations
    ;;
  api)
    wait_for_mysql
    prepare_dirs
    as_appuser uvicorn app.main:app \
      --host 0.0.0.0 --port 8000 \
      --proxy-headers \
      --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-*}"
    ;;
  admin-api)
    # 只挂管理接口：编辑、发布、权限、知识库、模型、渠道配置
    wait_for_mysql
    prepare_dirs
    export APP_ROLE=admin
    as_appuser uvicorn app.main:app \
      --host 0.0.0.0 --port 8000 \
      --proxy-headers \
      --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-*}"
    ;;
  runtime-api)
    # 只挂对外接口：分享页调用、公开素材、渠道回调
    wait_for_mysql
    prepare_dirs
    export APP_ROLE=runtime
    as_appuser uvicorn app.main:app \
      --host 0.0.0.0 --port 8000 \
      --proxy-headers \
      --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-*}"
    ;;
  worker)
    wait_for_mysql
    wait_for_redis
    prepare_dirs
    # 导入与维护分队列、分进程：长导入占满 imports worker 时，URL 同步 /
    # 清理 / 工作流资产过期仍能由 maintenance worker 正常执行。
    IMPORT_QUEUE="${CELERY_IMPORT_QUEUE:-imports}"
    MAINT_QUEUE="${CELERY_MAINTENANCE_QUEUE:-maintenance}"
    as_appuser celery -A app.core.celery_app.celery_app worker \
      -l info -Q "$IMPORT_QUEUE" \
      --concurrency "${CELERY_IMPORT_CONCURRENCY:-${CELERY_CONCURRENCY:-2}}" &
    import_pid=$!
    # 顺带消费旧的默认队列 celery：升级前还排在里面的维护任务不会被遗忘
    as_appuser celery -A app.core.celery_app.celery_app worker \
      -l info -Q "$MAINT_QUEUE,celery" \
      --concurrency "${CELERY_MAINTENANCE_CONCURRENCY:-1}" &
    maint_pid=$!
    trap 'kill "$import_pid" "$maint_pid" 2>/dev/null; wait' TERM INT
    # 任一 worker 退出就整体退出，让容器编排重启，而不是半瘫着继续服务
    while kill -0 "$import_pid" 2>/dev/null && kill -0 "$maint_pid" 2>/dev/null; do
      sleep 2
    done
    kill "$import_pid" "$maint_pid" 2>/dev/null || true
    wait "$import_pid" "$maint_pid" 2>/dev/null || true
    exit 1
    ;;
  beat)
    wait_for_mysql
    wait_for_redis
    prepare_dirs
    as_appuser celery -A app.core.celery_app.celery_app beat -l info
    ;;
  runtime-worker)
    # 消费运行待办表，执行已发布的工作流（RUN_DISPATCH=queue 时才有单子）
    wait_for_mysql
    wait_for_redis
    prepare_dirs
    as_appuser python -m app.runtime.worker
    ;;
  channel-dingtalk)
    wait_for_mysql
    prepare_dirs
    as_appuser python -m app.channels.dingtalk_worker "$@"
    ;;
  channel-feishu)
    wait_for_mysql
    prepare_dirs
    as_appuser python -m app.channels.feishu_worker "$@"
    ;;
  channel-generic)
    wait_for_mysql
    prepare_dirs
    as_appuser python -m app.channels.generic.worker "$@"
    ;;
  models)
    prepare_dirs
    as_appuser bash /app/deploy/models-init.sh
    ;;
  shell)
    prepare_dirs
    as_appuser sh
    ;;
  *)
    exec "$ROLE" "$@"
    ;;
esac
