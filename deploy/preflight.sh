#!/usr/bin/env bash
# 部署前环境检查（只读，不改系统）
set -uo pipefail

errors=0
warns=0

ok()   { printf "  [OK]   %s\n" "$1"; }
warn() { printf "  [WARN] %s\n" "$1"; warns=$((warns + 1)); }
fail() { printf "  [FAIL] %s\n" "$1"; errors=$((errors + 1)); }

echo "== 恩久智脑部署环境检查 =="

if command -v docker >/dev/null 2>&1; then
  ok "Docker: $(docker --version 2>/dev/null)"
else
  fail "未安装 Docker（参考 https://docs.docker.com/engine/install/）"
fi

if docker compose version >/dev/null 2>&1; then
  ok "Docker Compose: $(docker compose version --short 2>/dev/null)"
else
  fail "未安装 Docker Compose v2（docker compose 不可用）"
fi

if docker info >/dev/null 2>&1; then
  ok "Docker 守护进程可访问"
else
  fail "Docker 守护进程未启动，或当前用户无权限访问 /var/run/docker.sock"
fi

if command -v curl >/dev/null 2>&1; then
  ok "curl 可用（用于部署后访问检查）"
else
  warn "未安装 curl，部署后将跳过浏览器入口访问检查"
fi

arch="$(uname -m)"
case "$arch" in
  x86_64|amd64) ok "CPU 架构：$arch" ;;
  aarch64|arm64) warn "CPU 架构：$arch，需确认 torch/onnxruntime/av 有对应 wheel" ;;
  *) warn "CPU 架构：$arch，未验证" ;;
esac

mem_gb="$(awk '/MemTotal/ {printf "%.0f", $2/1024/1024}' /proc/meminfo 2>/dev/null || echo 0)"
if [ "${mem_gb:-0}" -ge 16 ]; then
  ok "内存：${mem_gb}GB"
elif [ "${mem_gb:-0}" -ge 8 ]; then
  warn "内存：${mem_gb}GB，文档/音视频解析高峰期可能 OOM（建议 16GB 以上）"
else
  warn "内存：${mem_gb}GB，低于建议最低配置（8GB），可能出现 OOM"
fi

script_dir="$(cd "$(dirname "$0")" && pwd)"
env_file="${script_dir}/.env"
get_env() {
  [ -f "$env_file" ] || return 0
  awk -v key="$1" 'BEGIN{FS="="} $1==key {sub(/^[^=]*=/, ""); print; exit}' "$env_file"
}

docker_root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)"
docker_root="${docker_root:-/var/lib/docker}"
disk_gb="$(df -Pk "$docker_root" 2>/dev/null | awk 'NR==2 {printf "%.0f", $4/1024/1024}' || echo 0)"
if [ "${disk_gb:-0}" -ge 120 ]; then
  ok "Docker 磁盘剩余（${docker_root}）：${disk_gb}GB"
elif [ "${disk_gb:-0}" -ge 60 ]; then
  warn "Docker 磁盘剩余（${docker_root}）：${disk_gb}GB，建议 120GB 以上"
else
  warn "Docker 磁盘剩余（${docker_root}）：${disk_gb}GB，可能不足"
fi

http_port="$(get_env HTTP_PORT)"; http_port="${http_port:-80}"
https_port="$(get_env HTTPS_PORT)"; https_port="${https_port:-443}"
for port in "$http_port" "$https_port"; do
  if command -v ss >/dev/null 2>&1; then
    if ss -lnt 2>/dev/null | awk '{print $4}' | grep -qE "[:.]${port}$"; then
      fail "端口 ${port} 已被占用"
    else
      ok "端口 ${port} 可用"
    fi
  else
    warn "没有 ss 命令，跳过端口 ${port} 检查"
  fi
done

echo
if [ "$errors" -gt 0 ]; then
  echo "检查未通过：$errors 项错误，$warns 项警告。请先修复错误再部署。"
  exit 1
fi
echo "检查通过（$warns 项警告）。"
