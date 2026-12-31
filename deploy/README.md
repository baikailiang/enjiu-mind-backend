# 恩久智脑 · 学校管理端精简部署

本目录用于部署学校管理端、资料库基础能力、桌面接入与静态分发：MySQL、Redis、MinIO、API、Celery worker/beat、初始化服务、可选前端与 nginx。
文档解析支持文档、图片、音频、视频；不再包含 RAG 问答、智能体引擎、长期记忆、知识图谱与代码沙箱。

## 1. 服务组成

| 组件 | 说明 |
| --- | --- |
| mysql / redis / minio | 常驻基础服务；MinIO 承载资料库文件、解析产物与专家/技能/连接器能力包 |
| init | 一次性初始化服务：执行 Alembic 迁移与初始管理员创建，成功后 API/worker/beat 才会启动 |
| api / worker / beat | 后端接口、文档解析 worker、URL 同步与媒体清理定时任务 |
| frontend（profile: `frontend`） | Next.js 前端镜像 |
| nginx（profile: `proxy`） | 反向代理、桌面端安装包/更新包静态分发；启用时必须同时启用 `frontend` |
| admin-api / runtime-api（profile: `split`，可选） | 按 `APP_ROLE` 拆分管理面与连接器 OAuth 回跳 |

默认 `COMPOSE_PROFILES=frontend,proxy`。对象存储使用内置 MinIO（桶 `enjiu-knowledge`，数据卷 `minio-data`），不再依赖外部对象存储。

## 2. 服务器要求

- Ubuntu 22.04/24.04 x86_64，Docker ≥ 24，Compose v2
- 建议 8C / 16GB 内存 / 120GB SSD（音视频解析高峰期更吃内存/磁盘）
- 可选 GPU：仅用于 FunASR 语音/视频转写 worker（见 `docker-compose.gpu.yml`）
- 出网：Docker 镜像、pip、HuggingFace/ModelScope 模型下载；模型 API 调用在界面按需配置

目录约定（支持自动探测，默认后端与前端为同级目录）：

```
/opt/enjiu-mind-backend
/opt/enjiu-mind-frontend
```

`install.sh` 会依次尝试 `FRONTEND_CONTEXT`、`../../enjiu-mind-frontend`、`../enjiu-mind-frontend`、`../frontend`、`./frontend` 等位置，并写回 `.env`。也可以手动在 `.env` 指定前端目录。

## 3. 首次部署

```bash
cd /opt/enjiu-mind-backend

# 推荐：自动生成 deploy/.env、随机密码、渲染 nginx、构建镜像、迁移初始化并启动
bash deploy/install.sh --domain=ai.example.com

# 可选：预下载 docling / FunASR / RapidOCR 模型（约 4GB）
bash deploy/install.sh --domain=ai.example.com --prefetch-models
```

`install.sh` 会：环境检查 → 生成 `.env` 和随机密码 → 渲染 nginx → 构建后端/前端镜像 → 启动 MySQL/Redis/MinIO → 由 `init` 服务自动迁移和初始化 → 启动全部服务 → 检查 API、前端和 Nginx 对外入口 → 输出管理员账号。

如果只想启动数据库等基础服务：

```bash
docker compose up -d mysql redis minio
```

初始化完成后，直接执行 `docker compose up -d` 也会由 `init` 服务自动执行幂等迁移和初始化。

## 4. HTTPS（桌面端接入必须）

桌面端生产配置要求 `serviceBaseUrl` 使用 HTTPS，因此只要学校管理端需要给桌面端使用，就必须配置证书。

把证书放到：

```text
deploy/nginx/certs/fullchain.pem
deploy/nginx/certs/privkey.pem
```

然后执行：

```bash
# 首次安装并要求必须启用 HTTPS（没有有效证书直接失败，不会退回 HTTP）
bash deploy/install.sh --domain=ai.example.com --require-https

# 已经部署过，仅更换/放置证书后重新渲染 nginx 并重启
bash deploy/install.sh --render-only
```

`install.sh` 会用 `openssl` 检查证书是否过期以及是否匹配 `DOMAIN`；证书有效时自动使用 `https.conf.template` 并把 `CORS_ORIGINS` 更新为 `https://域名`。不配置证书时仍可用 HTTP 启动，但脚本会明确警告：HTTP 仅适合浏览器管理测试，桌面端登录不可用。

## 5. 学校配置、桌面端分发与企业端同步

部署完成后，`deploy/data/` 下会自动准备：

```text
deploy/data/
  school-config.json      # 企业端下载的学校签名配置（可选）
  packages/               # 学校专属安装包目录 → https://域名/steplume/packages/
  updates/                # 学校独立更新包目录 → https://域名/steplume/updates/
```

- 学校签名配置：从企业端「租户详情 → 桌面端」下载 `school-config.json`，放到 `deploy/data/school-config.json`。容器内固定读取 `/app/data/school-config.json`。
- 构建执行器发布目录：
  - `PACKAGE_PUBLIC_DIR` 指向服务器上的 `deploy/data/packages`
  - `UPDATE_PUBLIC_DIR` 指向服务器上的 `deploy/data/updates`（或使用 `UPDATE_TENANT_DIRS_JSON` 按租户映射）
  - 这样桌面端可通过 `https://域名/steplume/updates/{win|mac}/{arch}/...` 自动更新。
- 企业端同步：编辑 `deploy/.env`，填写以下可选配置后执行 `docker compose up -d api`（或重启 api）：

```text
ENTERPRISE_API_BASE_URL=https://企业端地址
ENTERPRISE_TENANT_CODE=学校租户标识
ENTERPRISE_TENANT_SECRET=企业端签发的租户凭证
# 可选：
# ENTERPRISE_POOL_SYNC_TTL_SECONDS=60
# ENTERPRISE_HTTP_TIMEOUT_SECONDS=10
# ENTERPRISE_MODEL_SYNC_INTERVAL_SECONDS=5
# ENTERPRISE_MODEL_LEASE_SECONDS=30
```

## 6. GPU 版本（FunASR）

```bash
bash deploy/install.sh --gpu --domain=ai.example.com
```

`--gpu` 会让安装脚本统一使用 `docker-compose.gpu.yml` 叠加配置，只把 worker 换成 CUDA torch 镜像并设置 `FUNASR_DEVICE=cuda:0`；API、文档解析、beat、前端仍为 CPU 版本。

## 7. 部署后的界面配置

1. 「学校管理端 → 模型」登记并启用模型（本地模型 / 企业模型授权由平台同步）
2. 「资料库」创建知识库并导入资料；文档在 worker 中解析为 Markdown 与图片，供浏览和下载
3. 「专家管理 / 技能管理 / 连接器」按需维护学校能力与授权
4. 需要浏览器插件采集时，在账号菜单 →「浏览器插件」获取连接码

## 8. 日常命令

```bash
docker compose ps
docker compose logs -f api
docker compose restart api worker beat
docker compose down                 # 停止服务，数据卷保留
docker compose down -v              # ⚠️ 删除数据卷（含 mysql-data/minio-data），禁止随手执行
```

升级版本：

```bash
# 修改 .env 的 IMAGE_TAG
docker compose pull
docker compose --profile tools run --rm migrate   # 也可省略，docker compose up -d 会自动运行 init
docker compose up -d
```

## 9. 离线部署

```bash
# 制作机（有外网、有 Docker）
bash deploy/offline-prepare.sh --output=/opt/enjiu-offline
# 服务器
bash deploy/install.sh --domain=ai.example.com --offline-bundle=/opt/enjiu-offline
```

离线包包含后端/前端/基础服务镜像（含 MinIO）与 docling/funasr 模型卷。需要 GPU 时在制作和安装两端都加 `--gpu`；需要 HTTPS 时提前放证书并加 `--require-https`。
