# 代码执行沙箱运行时：OpenSandbox 会用它创建一次性容器。
# 构建后必须存在于“运行 OpenSandbox server 的那台宿主机”的 Docker 里。
#
#   docker build -f deploy/sandbox/Dockerfile -t enjiu-sandbox-runtime:1 deploy/sandbox
FROM node:20-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-pip bash coreutils ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace

# OpenSandbox 会覆盖入口并在容器里执行命令；默认保持常驻即可
CMD ["tail", "-f", "/dev/null"]
