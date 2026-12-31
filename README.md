# 恩久智脑 (Enjiu Mind) - 后端

> 河南恩久科技信息有限公司 · AI 后端管理平台服务端

基于 **Python + FastAPI** 构建的 AI 后端管理平台后端服务，提供智能体、知识库、模型、技能、工具等核心模块的统一管理 API。

## 技术栈

| 类别       | 技术                                          |
| ---------- | --------------------------------------------- |
| 语言       | Python 3.11+                                  |
| Web 框架   | FastAPI                                       |
| 数据验证   | Pydantic v2                                   |
| ORM        | SQLAlchemy 2.x                                |
| 数据库     | MySQL 8.0+                                    |
| 迁移工具   | Alembic                                       |
| 鉴权       | JWT (python-jose) + passlib (bcrypt)          |
| 异步任务   | Celery + Redis                                |
| 缓存       | Redis                                         |
| 配置管理   | pydantic-settings                             |
| 日志       | loguru / structlog                            |
| 测试       | pytest + httpx                                 |
| 依赖管理   | pip + requirements.txt / poetry               |

## 目录结构

```
enjiu-mind-backend/
├── app/                          # 应用主包
│   ├── __init__.py
│   ├── main.py                   # FastAPI 应用入口
│   │
│   ├── api/                      # 路由层
│   │   ├── __init__.py
│   │   ├── deps.py               # 公共依赖（鉴权、DB session 等）
│   │   └── v1/                   # API v1 版本
│   │       ├── __init__.py
│   │       ├── router.py         # v1 聚合路由
│   │       └── endpoints/        # 各业务模块端点
│   │           ├── __init__.py
│   │           ├── auth.py       # 登录 / 注册 / Token
│   │           ├── users.py      # 用户管理
│   │           ├── agents.py     # 智能体管理
│   │           ├── knowledge.py  # 知识库管理
│   │           ├── models.py     # 模型管理
│   │           ├── skills.py     # 技能管理
│   │           └── system.py     # 系统设置 / 监控
│   │
│   ├── core/                     # 核心配置与基础设施
│   │   ├── __init__.py
│   │   ├── config.py             # 配置加载（Settings）
│   │   ├── security.py           # JWT / 密码哈希
│   │   ├── logging.py            # 日志配置
│   │   └── exceptions.py         # 全局异常处理
│   │
│   ├── models/                   # SQLAlchemy ORM 模型
│   │   ├── __init__.py
│   │   ├── base.py               # 声明基类
│   │   ├── user.py
│   │   ├── agent.py
│   │   ├── knowledge.py
│   │   ├── model.py
│   │   └── skill.py
│   │
│   ├── schemas/                  # Pydantic 数据契约（DTO）
│   │   ├── __init__.py
│   │   ├── common.py             # 通用响应/分页模型
│   │   ├── user.py
│   │   ├── agent.py
│   │   ├── knowledge.py
│   │   ├── model.py
│   │   └── skill.py
│   │
│   ├── services/                 # 业务服务层
│   │   ├── __init__.py
│   │   ├── user_service.py
│   │   ├── agent_service.py
│   │   └── ...
│   │
│   └── db/                       # 数据库连接与会话
│       ├── __init__.py
│       ├── base_class.py         # 声明基类
│       ├── session.py            # SessionLocal / engine
│       └── init_db.py            # 初始化数据
│
├── alembic/                      # 数据库迁移
│   ├── env.py
│   ├── script.py.mako
│   └── versions/
│
├── tests/                        # 测试用例
│   ├── __init__.py
│   ├── conftest.py
│   ├── api/
│   └── services/
│
├── scripts/                      # 运维 / 初始化脚本
│   ├── check_formats.py
│   ├── eval_chunking.py
│   └── migrate_milvus_permissions.py
│
├── deploy/                       # 全功能 Docker 一键部署
│   ├── Dockerfile                # 后端镜像
│   ├── docker-compose.yml        # 全功能编排
│   ├── .env.full.example         # 部署配置模板
│   ├── install.sh                # 一键安装脚本
│   ├── preflight.sh              # 部署前检查
│   ├── entrypoint.sh             # 容器统一入口
│   ├── models-init.sh            # 模型预下载
│   ├── sandbox/                  # 沙箱运行时与配置
│   ├── nginx/                    # 反向代理模板
│   ├── mem0/ · agent-engine/     # 长期记忆配置
│   └── README.md                 # 部署文档
│
├── .env.example                  # 环境变量样例（非 Docker）
├── .dockerignore
├── .gitignore
├── requirements.txt              # Python 依赖
├── alembic.ini                   # Alembic 配置
└── README.md
```

## Docker 一键部署（推荐）

学校管理端精简部署（MySQL/Redis/MinIO/API/Celery/前端/nginx，自动迁移与初始化）：

```bash
# 后端与前端放在同级目录，例如 /opt/enjiu-mind-backend 与 /opt/enjiu-mind-frontend
cd /opt/enjiu-mind-backend
bash deploy/install.sh --domain=ai.example.com
```

需要给桌面端使用时，把 HTTPS 证书放到 `deploy/nginx/certs/fullchain.pem` 与 `privkey.pem`，然后执行：

```bash
bash deploy/install.sh --domain=ai.example.com --require-https
```

`install.sh` 会自动生成 `.env` 和随机密码、渲染 nginx、构建前后端镜像、运行迁移初始化并检查访问入口。详细说明（桌面端静态下载、企业端同步、离线部署、GPU）见 [deploy/README.md](deploy/README.md)。本地开发/手动安装继续看下面的步骤。

## 快速开始

### 1. 准备环境

- Python 3.11+
- MySQL 8.0+
- Redis 7+ （可选，用于缓存与异步任务）

### 2. 安装依赖

```bash
# 创建虚拟环境
python -m venv .venv

# 激活虚拟环境
# Windows PowerShell
.venv\Scripts\Activate.ps1
# Windows CMD
.venv\Scripts\activate.bat
# macOS / Linux
source .venv/bin/activate

# 安装依赖
pip install -r requirements.txt
```

### 3. 配置环境变量

```bash
cp .env.example .env
# 编辑 .env，填入数据库连接、JWT 密钥等
```

### 4. 初始化数据库

```bash
# 创建数据库
mysql -u root -p -e "CREATE DATABASE enjiu_mind CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"

# 执行迁移
alembic upgrade head

# 初始化基础数据
python -m app.db.init_db
```

### 5. 启动服务

```bash
# 开发模式（热重载）
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# 后台运行可用 nohup / systemd，生产建议直接用 Docker 部署
```

### 6. 启动 Celery worker

文档解析等耗时任务由 Celery worker 执行，**API 进程和 worker 进程都要起**，否则导入任务会一直停在「导入中」。前置依赖是 Redis（见 `.env` 的 `REDIS_*`）。

```bash
# Linux / macOS：本地开发可以一个 worker 同时消费两个队列
celery -A app.core.celery_app.celery_app worker -l info -Q imports,maintenance --concurrency=2

# Windows：prefork 池在 Windows 上不可用，必须指定 solo 或 threads 池
celery -A app.core.celery_app.celery_app worker -l info -Q imports,maintenance -P solo
```

生产部署使用 `deploy/entrypoint.sh worker`：它会按 `CELERY_IMPORT_QUEUE`（默认 `imports`）和 `CELERY_MAINTENANCE_QUEUE`（默认 `maintenance`）分别启动两个 worker，长导入不会阻塞 URL 同步、清理等维护任务。

要点：

- `solo` 池同时只能跑一个任务，本地开发够用；Linux 上用默认 prefork 池配 `--concurrency` 控制并发。
- worker 被 kill 或 OOM 时，消息会由 broker 重新投递（`task_acks_late` + `task_reject_on_worker_lost`），任务从 `processing` 被重新领取继续跑；连续失败达到 `IMPORT_TASK_MAX_ATTEMPTS` 次后判为失败，不会无限重试。
- `CELERY_VISIBILITY_TIMEOUT` 必须大于 `CELERY_TASK_TIME_LIMIT`，否则长任务还在跑就会被重复投递。

访问：

- API 根路径：http://localhost:8000
- Swagger UI：http://localhost:8000/docs
- ReDoc：http://localhost:8000/redoc

## API 版本规范

所有接口统一前缀 `/api/v1`，例如：

```
POST   /api/v1/auth/login
POST   /api/v1/auth/register
GET    /api/v1/users/me
GET    /api/v1/agents
POST   /api/v1/agents
...
```

## 开发规范

- **代码风格**：遵循 PEP 8，使用 `black` + `isort` 格式化，`ruff` 做静态检查
- **类型注解**：所有公共函数必须包含类型注解
- **Git 规范**：使用 Conventional Commits（feat / fix / docs / refactor ...）
- **测试要求**：新增业务逻辑必须配套单元测试

## 许可证

Copyright © 2026 河南恩久科技信息有限公司. All Rights Reserved.


## 桌面端学校配置

- 桌面端登录接口：`/api/v1/desktop-auth/*`
- 健康检查：`GET /api/v1/desktop-auth/health`
- 签名配置刷新：`GET /api/v1/desktop-auth/config`，读取环境变量 `DESKTOP_SCHOOL_CONFIG_PATH` 指向的签名 `school-config.json`
- 学校独立更新目录（如 `/steplume/updates`）由学校服务器 Nginx/静态存储按企业管理端生成的更新目录包托管
