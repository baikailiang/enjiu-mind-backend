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

arch="$(uname -m)"
case "$arch" in
  x86_64|amd64) ok "CPU 架构：$arch" ;;
  aarch64|arm64) warn "CPU 架构：$arch，需确认 torch/onnxruntime/av 有对应 wheel" ;;
  *) warn "CPU 架构：$arch，未验证" ;;
esac

mem_gb="$(awk '/MemTotal/ {printf "%.0f", $2/1024/1024}' /proc/meminfo 2>/dev/null || echo 0)"
if [ "${mem_gb:-0}" -ge 30 ]; then
  ok "内存：${mem_gb}GB"
elif [ "${mem_gb:-0}" -ge 15 ]; then
  warn "内存：${mem_gb}GB，全功能可用但批量导入/ASR 高峰期可能 OOM（建议 32GB）"
else
  warn "内存：${mem_gb}GB，低于全功能最低建议（16GB），可能出现 OOM"
fi

disk_gb="$(df -Pk /var/lib/docker 2>/dev/null | awk 'NR==2 {printf "%.0f", $4/1024/1024}' || echo 0)"
if [ "${disk_gb:-0}" -ge 250 ]; then
  ok "Docker 磁盘剩余：${disk_gb}GB"
elif [ "${disk_gb:-0}" -ge 120 ]; then
  warn "Docker 磁盘剩余：${disk_gb}GB，全功能建议 250GB 以上"
else
  warn "Docker 磁盘剩余：${disk_gb}GB，可能不足"
fi

map_count="$(sysctl -n vm.max_map_count 2>/dev/null || echo 0)"
if [ "${map_count:-0}" -ge 262144 ]; then
  ok "vm.max_map_count=$map_count"
else
  fail "vm.max_map_count=$map_count（Milvus/Neo4j 需要 262144）：sudo sysctl -w vm.max_map_count=262144"
fi

for port in 80 443; do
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

host_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
if [ -n "${host_ip:-}" ]; then
  ok "宿主机 IP：$host_ip（将写入 OpenSandbox 配置）"
else
  warn "未取到宿主机内网 IP，请手工设置 .env 的 OPENSANDBOX_HOST_IP"
fi

if docker info 2>/dev/null | grep -qi nvidia; then
  ok "检测到 NVIDIA 运行时（可选启用 GPU 版 TEI）"
else
  warn "未检测到 NVIDIA 运行时；TEI 将使用 CPU（功能可用，批量向量化较慢）"
fi

echo
if [ "$errors" -gt 0 ]; then
  echo "检查未通过：$errors 项错误，$warns 项警告。请先修复错误再部署。"
  exit 1
fi
echo "检查通过（$warns 项警告）。"
