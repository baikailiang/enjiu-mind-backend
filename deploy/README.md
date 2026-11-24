# 全功能 Docker 一键部署

本目录把后端、前端、数据库、对象存储、向量库、向量服务、图数据库、长期记忆、代码沙箱和渠道进程编排成一套 compose，换服务器只需准备 `.env` 后执行一条命令。

## 1. 服务组成

| 组件 | 实现 | profile |
|---|---|---|
| API / Celery worker / beat / 渠道进程 | 后端镜像 | 常驻 |
| MySQL 8 / Redis 7 | 官方镜像 | 常驻 |
| 对象存储 | MinIO | `storage` |
| 向量库 | Milvus 2.5 + etcd | `vector` |
| 本地向量化 | Hugging Face TEI + `BAAI/bge-m3` | `vector` |
| 知识图谱 | Neo4j 5 | `graph` |
| 文档智能体 | agent-engine（dsh + 文档工具） | 常驻 |
| 任务智能体 | agent-engine-task（dsh + shell/文件 + 任务工具） | 常驻 |
| 长期记忆 | agent-engine-memory（独立服务）+ mem0 + pgvector | `memory` |
| 代码沙箱 | OpenSandbox server + 宿主 Docker | `sandbox` |
| 钉钉/飞书/企微 | 三个独立渠道进程 | `channels` |
| 前端 | Next.js 镜像 | `frontend` |
| 网关 | nginx（HTTP/HTTPS） | `proxy` |

`COMPOSE_PROFILES` 在 `.env` 中控制启用哪些组件；默认是全功能。

注意：`proxy`（nginx）会代理 `/` 到 `frontend`，启用 `proxy` 时必须同时启用 `frontend`；其余组件可单独开关。

## 2. 服务器要求

- Ubuntu 22.04/24.04，x86_64，Docker ≥ 24，Compose v2
- 推荐：16 vCPU / 32GB 内存 / 300GB SSD
- 最低：8 vCPU / 16GB（高峰期可能 OOM）
- GPU 可选：1×L4/4090 24G，可把 `TEI_IMAGE` 换成 `gpu-1.8` 并把 ASR 切到 `cuda:0`（需 CUDA 版 torch，见 Dockerfile 注释）
- 内核参数：`vm.max_map_count=262144`
- 出网：Docker 镜像、pip、HuggingFace/ModelScope 模型下载；模型 API 调用

目录约定（可改 `.env` 的 `FRONTEND_CONTEXT` / `AGENT_ENGINE_CONTEXT`）：

```
/opt/enjiu-mind-backend
/opt/enjiu-mind-frontend
/opt/agent-engine
```

## 3. 首次部署

```bash
# 1) 服务器准备
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER      # 重新登录
echo "vm.max_map_count=262144" | sudo tee -a /etc/sysctl.conf
sudo sysctl -p

# 2) 放好代码后
cd /opt/enjiu-mind-backend
cp deploy/.env.full.example deploy/.env
vi deploy/.env
#    必填：DOMAIN、LLM_API_KEY；本地模型还要填 LLM_MODEL
#    __GENERATE__ 会自动生成随机密码

# 3) 一键部署
bash deploy/install.sh --domain=ai.example.com

# 可选：预下载 docling/FunASR/RapidOCR 模型（约 4GB）
bash deploy/install.sh --domain=ai.example.com --prefetch-models
```

`install.sh` 会：环境检查 → 生成随机密码 → 构建后端/沙箱/前端/agent-engine → 渲染 nginx 与沙箱配置 → 启动基础服务 → 数据库迁移与初始化 → 启动全部服务 → 输出管理员账号。

HTTPS：把证书放到 `deploy/nginx/certs/fullchain.pem` 与 `privkey.pem`，重新执行 install（或重新渲染 `nginx/default.conf` 后 `docker compose restart nginx`）。没有证书时先以 HTTP 启动。

## 3.1 GPU 版本（TEI + FunASR）

CPU 版本保持原样；GPU 是叠加出来的另一套编排，随时可以二选一部署。

### 前置条件

- NVIDIA GPU（建议 16GB 显存以上；TEI 与 FunASR 共用显存）
- NVIDIA 驱动支持 CUDA 12.6（通常驱动 >=560；`nvidia-smi` 能看到 GPU）
- 安装 `nvidia-container-toolkit` 并重启 Docker，`docker info` 能看到 nvidia runtime

### 部署 GPU 版本

```bash
cd enjiu-mind-backend
cp deploy/.env.full.example deploy/.env
vi deploy/.env        # DOMAIN、LLM_API_KEY、LLM_MODEL
bash deploy/install.sh --gpu --domain=ai.example.com
```

`--gpu` 会自动叠加 [docker-compose.gpu.yml](docker-compose.gpu.yml)：

| 服务 | CPU 版本 | GPU 版本 |
|---|---|---|
| TEI（bge-m3） | `cpu-1.8` 镜像 | 按 GPU 架构自动选镜像（T4=turing-1.8、A100=1.8、A10/A40=86-1.8、4090/L4=89-1.8、H100=90-1.8）+ NVIDIA 设备预留 |
| worker（FunASR） | CPU 版 torch | CUDA 12.6 版 torch + `FUNASR_DEVICE=cuda:0` |
| API / beat / 渠道 / 迁移 / 文档解析 | CPU | 不变（CPU） |

TEI 的 GPU 镜像会按显卡 compute capability 自动选择；如有特殊型号，可在 `.env` 手动固定 `TEI_GPU_IMAGE`。

GPU worker 使用独立镜像 `BACKEND_GPU_IMAGE:GPU_IMAGE_TAG`，不会覆盖 CPU 镜像。GPU 镜像（CUDA torch）比 CPU 版大约多 5–7GB。

显存建议：bge-m3 约 3–4GB，FunASR 约 4GB；两张卡可用 `GPU_COUNT=0,1` 或 `all` 控制可见设备。最低 8GB，推荐 16GB 以上。

### 在 CPU / GPU 之间切换

两种版本共用同一套数据卷（MySQL、MinIO、Milvus、Neo4j、模型缓存等），切换只换镜像和编排：

```bash
# 切到 GPU
bash deploy/install.sh --gpu --domain=ai.example.com
# 切回 CPU
bash deploy/install.sh --domain=ai.example.com
```

不会删除业务数据；模型缓存同样复用。

### GPU 离线包

在有 GPU 的制作机上：

```bash
bash deploy/offline-prepare.sh --gpu --output=/opt/enjiu-offline-gpu
```

服务器：

```bash
bash deploy/install.sh --gpu --domain=... --offline-bundle=/opt/enjiu-offline-gpu
```

GPU 包与 CPU 包不能混用（`manifest.env` 会标记 `BUNDLE_KIND`，安装脚本会直接拒绝不匹配的组合）。制作 GPU 离线包的机器本身必须有可用 GPU。

## 4. 部署后的界面配置（数据配置，无法预置）

1. 模型中心 → 向量模型：新增“本地部署” bge-m3
   - API Base：`http://tei:80/v1`
   - 维度：`1024`
   - 设为默认
2. 模型中心 → 深度思考：登记 LLM（API Base / Key），并设一个默认模型
   - 任务中心和文档问答里的模型下拉都来自这里；选中后按次传给 agent-engine，覆盖引擎默认模型。
   - 若模型跑在宿主机，API Base 填 `http://host.docker.internal:<端口>/v1`，不要填 `127.0.0.1`（compose 已为 api、两个 agent-engine 和 mem0 配置 host-gateway）。
   - 本地模型的实际模型 ID 同时填到 `.env` 的 `LLM_MODEL`，作为模型中心不可用或调用方未选模型时的兜底。
3. 模型中心 → 视觉理解：需要图片/视频理解时登记
4. 知识库：新建并导入文档，确认能检索
5. 渠道：填钉钉/飞书/企微凭据；有平台回调的渠道填 `https://域名/api/v1/channels/...`
6. 智能体：创建应用、开启长期记忆、配置分享访问控制

> 注意：知识库实际使用哪个向量模型，只认“模型中心 → 向量模型”的记录；`LOCAL_EMBEDDING_API_BASE` 只用于本地默认与全局图谱。`EMBEDDING_BATCH_SIZE` 必须 ≤ TEI 的 `TEI_MAX_CLIENT_BATCH_SIZE`。

### 智能体引擎（文档 / 任务）

一键部署会启动四个相互隔离的 agent-engine：

- `agent-engine`：文档智能体；`disable_shell_tools=true`、只读文档工具；
- `agent-engine-task`：通用任务智能体；`disable_shell_tools=false`、`include_editor_tool=true`、`sandbox.mode=workspace-write`，工具目录为 `tools_task`；
- `agent-engine-team`：Team 智能体引擎；独立 DSH_HOME/工作区/Token，使用 `config.team.yaml` 的 Team presets；
- `agent-engine-memory`：平台级长期记忆；runtime 固定 mock，只提供 `/v1/memory/*`，记忆正文存 mem0。

四者使用独立 DSH_HOME（记忆服务不需要）、工作区、storage 和引擎 Token；文档工具和任务工具分别通过 `AGENT_TOOL_TOKEN` / `AGENT_TASK_TOOL_TOKEN` 回调 `http://api:8000`。Team 引擎只在团队任务时使用，未配置 `AGENT_TEAM_ENGINE_URL` 时团队模式不可用。任务引擎不再保存平台记忆，recall/capture 全部转发到 `agent-engine-memory`（`TASK_MEMORY_REMOTE_URL` / `TASK_MEMORY_REMOTE_TOKEN`）。

**可选：把任务/Team 引擎的 shell/fs 切到 OpenSandbox（B1）**  
在测试租户先设置：

```env
OPENSANDBOX_ENABLED=true
DSH_SANDBOX_BACKEND=opensandbox
```

引擎会通过 `dsh-opensandbox-bridge` 插件替换 `ctx.shell`/`ctx.fs`，模型仍看到 `bash/read/write`，但执行发生在 OpenSandbox 容器内；OpenSandbox 不可用时执行失败关闭，不回退宿主机。默认 `local`，不影响现有任务/文档引擎。

**OpenSandbox P0 安全基线**  
`sandbox/sandbox.toml.template` 现在强制：

- `[server]` 通过 `OPENSANDBOX_SERVER_API_KEY` 启用 API Key，不再使用 `OPENSANDBOX_INSECURE_SERVER=YES`；
- `[egress]` 使用 `mode = "dns+nft"`，阻断 DNS、直连 IP、云元数据和内网访问；
- `[storage] allowed_host_paths = []`，拒绝所有宿主 bind mount；
- `[docker] sandbox_binds = []`，不允许 Server 级全局宿主挂载；
- `[docker] publish_host` 默认 `172.17.0.1`，不要把 40000–60000 端口发布到 `0.0.0.0`。

部署后至少验证：无 Key/错 Key 返回 401；带 `networkPolicy` 的沙箱内 `curl 1.1.1.1`、`curl 169.254.169.254`、访问内网服务均失败；带 host volume 的创建被拒绝。

任务引擎启用 dsh 原生 subagent：子代理继承父任务的工作目录、模型和工具，通过 `send_message` 回传结果；委派深度由 `native_subagent_max_depth` 控制（默认 1，禁止子代理继续委派）。

agent-engine 镜像构建时会从 `DSH_REPO_URL` 安装 dsh SDK，并编译 `plugins/tool-bridge`。任务引擎使用 dsh 原生 subagent，**必须把 `DSH_REF` 固定到包含 `@deepseek-ai/dsh-subagent` 的 tag**；当前默认固定为 `dsh-v0.2.2-rc.2`。dsh 0.2.2-rc.2 要求 Node.js >=24.9，镜像使用 `node:24-bookworm-slim` 提供 Node/npm，本地 `start-local.bat` 也会检查 Node 版本。不要使用 `main`，否则上游变化可能让原生工具消失。`DSH_REF` 与 `DSH_NPM_VERSION` 必须成对匹配：前者是源码 tag，后者是 npm 全局运行时版本；升级 dsh 时两个一起改。离线包在制作机上构建镜像，因此服务器不需要再访问 GitHub。

一套 compose 对应一个租户。多租户请为每个租户部署一套，不要多个租户共用一个带有平台 Token 的引擎。

模型配置分两层：

- **用户选择**：任务中心和文档问答的模型下拉都来自模型中心；后端把选中的模型（未选择时用默认模型）随运行请求传给 agent-engine。
- **部署兜底**：`.env` 只保留 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`。两个 agent-engine 的智能体 YAML 和引擎配置都读取 `${LLM_MODEL:deepseek-flash}`；`MEM0_LLM_MODEL` 留空时由安装脚本自动设为 `LLM_MODEL`，记忆要单独用便宜模型时再覆盖。

也就是说，日常只需要在模型中心选默认模型，并在 `.env` 配一套地址、Key 和兜底模型。用户选中的模型优先于 `LLM_*`。agent-engine 本身仍是 CPU 服务，GPU 只用于 TEI 和 FunASR worker，不需要给 agent-engine 另做 GPU 版本。

### 知识库音视频上传大小

前端口径（`components/knowledge/add-data-wizard/utils.ts` 的 `MAX_FILE_SIZES`）：

- 音频 ≤ 300MB
- 视频 ≤ 1GB

知识库上传接口是流式写存储，后端不按文件大小拦截；nginx 的 `client_max_body_size` 是第一道硬闸。仓库模板已设为 `1200m`，足够 1GB 视频加 multipart 余量。

如果使用自定义 nginx、云负载均衡或 WAF，需要同步放行请求体：

```nginx
client_max_body_size 1200m;
# 可选：大文件直接流给后端，避免 nginx 先落盘一整份
proxy_request_buffering off;
```

修改 `deploy/nginx/http.conf.template`、`deploy/nginx/https.conf.template` 后重新渲染，或直接修改生成后的 `deploy/nginx/default.conf`，然后执行：

```bash
docker compose restart nginx
```

另外两点：

- 1GB 视频或长音频的处理时间可能超过 Celery 默认 1800 秒硬超时；按需调大 `CELERY_TASK_TIME_LIMIT` / `CELERY_TASK_SOFT_TIME_LIMIT`，并确保 `CELERY_VISIBILITY_TIMEOUT` 大于硬超时。
- 预留足够磁盘：音频会先抽成 WAV，视频深度模式还会抽帧并保存中间文件。

## 5. 日常命令

```bash
docker compose ps
docker compose logs -f api
docker compose restart api worker beat
docker compose down                 # 停止，数据卷保留
docker compose down -v              # ⚠️ 删除数据卷，禁止随手执行
```

升级版本：

```bash
# 改 .env 的 IMAGE_TAG
docker compose pull
docker compose --profile tools run --rm migrate
docker compose up -d
```

从旧版本升级到统一模型配置时，在 `.env` 补 `LLM_MODEL`；如果希望记忆也跟随它，把 `MEM0_LLM_MODEL` 留空后重新执行 `install.sh`，脚本会自动补齐。已有值不会被覆盖，需要主动清空。

如果旧 `.env` 里仍是 `DSH_REF=main`，升级前改成 `DSH_REF=dsh-v0.2.2-rc.2`（或另一个包含 `@deepseek-ai/dsh-subagent` 的 tag），否则重建镜像后任务引擎的原生 subagent 可能不可用。

回滚：把 `IMAGE_TAG` 改回旧版本 → `docker compose pull` → `up -d`；若执行过不兼容迁移，先恢复数据库备份。

## 6. 镜像仓库模式（推荐生产）

```bash
# 开发机 / CI
docker build -f deploy/Dockerfile -t registry.example.com/enjiu/mind-backend:1.0.0 .
docker push registry.example.com/enjiu/mind-backend:1.0.0
# 前端、沙箱、agent-engine 同理

# 服务器
docker login registry.example.com
bash deploy/install.sh --domain=ai.example.com --no-build
```

`--no-build` 会直接 `docker compose pull`，不在服务器上编译。

## 7. 离线部署

离线包在“有外网、有 Docker”的机器上制作，包含镜像和全部本地模型；服务器只负责加载和启动。

### 7.1 制作离线包（有网机器）

```bash
cd enjiu-mind-backend
bash deploy/offline-prepare.sh --output=/opt/enjiu-offline
```

它会：

1. 生成制作用的 `.env`（不会打进离线包）
2. 拉基础镜像，构建后端/前端/agent-engine/沙箱镜像
3. 启动 TEI 下载 bge-m3，执行 `models-init` 下载 docling/FunASR/RapidOCR
4. 导出：`images.tar.gz`、`docling-models.tar.gz`、`funasr-models.tar.gz`、`tei-data.tar.gz`、`manifest.env`、`SHA256SUMS`

制作机需要三个仓库同级（后端、前端、agent-engine），磁盘预留 60GB 以上。

### 7.2 服务器离线安装

前提：服务器已安装 Docker 与 Compose v2（离线装 Docker 需自行准备安装包），并已拷贝：

- `enjiu-mind-backend/` 整个目录
- 离线包目录（如 `/opt/enjiu-offline`）

```bash
cd /opt/enjiu-mind-backend
cp deploy/.env.full.example deploy/.env
vi deploy/.env          # 填 DOMAIN、LLM_API_KEY（或内网 LLM 网关的 Key）、LLM_MODEL

bash deploy/install.sh   --domain=ai.example.com   --offline-bundle=/opt/enjiu-offline   --verify-bundle          # 可选：先校验 SHA256SUMS
```

安装脚本会：

1. 校验离线包、套用 `manifest.env` 的镜像版本
2. `docker load` 全部镜像
3. 把 docling / FunASR / TEI 模型恢复进对应命名卷（卷已有数据时跳过，不会覆盖）
4. 启动基础服务 → 迁移 → 启动全部服务，全程 `--pull never`，不访问外网
5. TEI 直接从 `tei-data` 卷加载 bge-m3，不再下载

### 7.3 注意事项

- 离线包**不包含 `.env`**；服务器上的密码/域名由安装脚本重新生成。
- 制作机与目标服务器必须同为 Linux x86_64；在其他架构上制作的镜像不能直接用。
- 完全无外网时，模型中心必须登记**内网可达**的 LLM/VLM 接口；否则只有本地解析、向量化和检索可用，对话/总结/图谱抽取会失败。
- 离线包与服务器 `.env` 的项目名（`COMPOSE_PROJECT_NAME`）可以不同，模型卷会按服务器项目名导入。
- 升级离线版本：重新制作离线包 → 再次执行 `install.sh --offline-bundle`（镜像版本自动套用）。已有模型卷默认跳过；如果新包里的模型有更新，加 `--refresh-models` 覆盖导入。
- 校验：`cd /opt/enjiu-offline && sha256sum -c SHA256SUMS`。

## 8. 备份

至少备份：

- MySQL：`docker compose exec mysql mysqldump -uroot -p --single-transaction enjiu_mind > backup.sql`
- MinIO：应用桶（原文档/解析产物/素材）与 Milvus 桶
- Neo4j：`neo4j-admin database dump`
- `.env` 与 `deploy/mem0/config.yaml`、`deploy/agent-engine/config.yaml`
- 模型缓存（docling/funasr/tei）可重新下载，不必备份

## 9. 常见问题

**TEI 批次 422**：`EMBEDDING_BATCH_SIZE` 大于 TEI 的 `--max-client-batch-size`，两边改一致后重启。

**Milvus 起不来**：先看 etcd 是否健康、`vm.max_map_count` 是否 262144；Milvus 使用 MinIO 的 `milvus` 桶，确认 MinIO 已启动。

**OpenSandbox 创建沙箱失败**：
- `sandbox/sandbox.toml` 的 `host_ip` 必须是宿主机真实内网 IP
- 宿主机必须存在 `enjiu-sandbox-runtime:1` 与 `opensandbox/execd:v1.1.0`
- 8090 不要暴露公网；挂载 Docker socket 等同宿主 root 权限，务必用专用机器

**分享页打不开**：确认 `frontend` profile 已启用、前端镜像构建成功、nginx 的 `/` 指向 frontend。

**IP 白名单/客户端限额不准**：请求必须经过 nginx，且 nginx 覆盖 `X-Forwarded-For`；后端启动参数带 `--proxy-headers`。

**内存不足**：把 `CELERY_IMPORT_CONCURRENCY`（导入 worker）和 `CELERY_MAINTENANCE_CONCURRENCY`（维护 worker）调成 1；Milvus/TEI/Neo4j 内存参数下调；或拆到多台机器。

## 10. 安全清单

- `.env` 权限 600，不提交仓库
- `APP_DEBUG=False`，`SECRET_KEY` 必须是随机值
- 只暴露 80/443；MySQL/Redis/MinIO/Milvus/Neo4j/TEI/沙箱全部走内部网络
- `LLM_API_KEY`、渠道密钥只放 `.env`
- 定期更新基础镜像与依赖
