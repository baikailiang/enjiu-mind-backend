"""
应用配置：基于 pydantic-settings，从环境变量（.env）加载。
"""
import logging
import sys
from pathlib import Path
from functools import lru_cache
from typing import List

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger(__name__)

# 出厂默认密钥。生产环境若仍用它，JWT 的签名密钥就是公开的，任何人都能伪造
# token —— 启动时必须拦住，而不是等到被人利用（见 Settings 的启动自检）
_DEFAULT_SECRET_KEY = "change-me-in-production-please-use-a-long-random-string"


class Settings(BaseSettings):
    """全局配置。所有字段均可通过环境变量覆盖。"""

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # 应用基础
    APP_NAME: str = "恩久智脑"
    APP_ENV: str = "dev"
    APP_DEBUG: bool = True
    APP_VERSION: str = "0.1.0"
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    APP_API_PREFIX: str = "/api/v1"

    # 进程角色：同一个镜像可以起成不同角色，互不加载对方的接口。
    # - all      : 管理 + 运行都挂（默认，等价于改造前，本地开发和单进程部署用它）
    # - admin    : 只挂管理接口（编辑、发布、权限、知识库、模型…）
    # - runtime  : 只挂对外接口（分享页调用、公开素材、渠道回调）
    APP_ROLE: str = "all"

    # 安全 / JWT

    SECRET_KEY: str = _DEFAULT_SECRET_KEY
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 默认 1 天

    # MySQL
    MYSQL_HOST: str = "127.0.0.1"
    MYSQL_PORT: int = 3306
    MYSQL_USER: str = "root"
    MYSQL_PASSWORD: str = ""
    MYSQL_DB: str = "enjiu_mind"
    MYSQL_CHARSET: str = "utf8mb4"

    # CORS
    CORS_ORIGINS: str = (
        "http://localhost:3000,http://127.0.0.1:3000,"
        "http://localhost:4000,http://127.0.0.1:4000"
    )

    # 初始超级管理员（init_db 时使用）
    FIRST_SUPERUSER_USERNAME: str = "admin"
    FIRST_SUPERUSER_PASSWORD: str = "admin@123456"

    # MaxKB 只读拉取（迁移功能）：只允许访问这些主机的 HTTPS 接口。
    # 拉取路径固定为 MaxKB 的 admin API（登录 + 应用 + 工具详情），不含任何写接口。
    MAXKB_READONLY_BASE_URL: str = "https://ai.ejkj.top"
    MAXKB_READONLY_ALLOWED_HOSTS: str = "ai.ejkj.top"

    # 文件上传 / 文档解析输出目录
    UPLOAD_DIR: str = "uploads"
    PARSED_DIR: str = "parsed"

    # 知识库上传的服务端硬限制（不能只依赖前端和 nginx）：
    # 单文件上限与前端视频上限保持一致（1GB）并留 multipart 余量；
    # 单批文件数兜住文件夹批量上传；每分钟提交次数按 (租户, 用户) 限流。
    KNOWLEDGE_UPLOAD_MAX_FILE_BYTES: int = 1200 * 1024 * 1024
    KNOWLEDGE_UPLOAD_MAX_FILES: int = 200
    KNOWLEDGE_UPLOAD_RATE_LIMIT_PER_MINUTE: int = 30

    # 同一个 URL 来源的抓取超时和最大响应体大小
    URL_CRAWL_TIMEOUT: float = 30.0
    URL_MAX_HTML_BYTES: int = 10 * 1024 * 1024
    URL_MAX_ATTACHMENT_BYTES: int = 100 * 1024 * 1024
    # 单次同步的硬上限：页面数（不管向导填多少）与总下载字节。
    # 防止一个资源站把磁盘、带宽和解析队列一次性占满。
    URL_MAX_PAGES_HARD_LIMIT: int = 2000
    URL_MAX_TOTAL_BYTES: int = 2 * 1024 * 1024 * 1024
    # 是否允许访问私网地址；生产环境必须保持 False
    URL_ALLOW_PRIVATE_HOSTS: bool = False

    # ── 工作流代码节点 ────────────────────────────────────────────────────
    # 代码节点在 OS 子进程里跑用户提交的 Python/JS。我们已经做了最小环境变量
    # （密钥不随 os.environ 泄漏）、一次性临时工作目录、POSIX 资源上限，
    # 但**读绝对路径文件与联网仍然挡不住** —— 那需要容器隔离。
    # 因此给一个总开关：对安全要求高的部署直接关掉这个节点。
    # 关掉后 code 节点会在校验阶段被拒绝，已存在的工作流运行时会得到可读错误。
    WORKFLOW_CODE_NODE_ENABLED: bool = True

    # ── OpenSandbox 隔离执行 ──────────────────────────────────────────────
    # code 节点与技能包脚本都通过 OpenSandbox 执行；没有配置 API Key 时，
    # code 节点默认 fail-closed，不再回退到本机子进程。仅在本地开发时可显式
    # 把 CODE_EXECUTION_BACKEND 设为 local。
    # 生产环境务必把 OPENSANDBOX_API_KEY 放在环境变量/密钥管理系统里，不要入库。
    CODE_EXECUTION_BACKEND: str = "opensandbox"  # opensandbox / local / auto
    OPENSANDBOX_DOMAIN: str = "127.0.0.1:8090"
    OPENSANDBOX_PROTOCOL: str = "http"
    OPENSANDBOX_API_KEY: str = ""
    # 后端无法直连沙箱数据面时（如 Docker 在远端、K8s ingress），走 Server 代理。
    OPENSANDBOX_USE_SERVER_PROXY: bool = True
    OPENSANDBOX_IMAGE: str = "enjiu-sandbox-runtime:1"
    OPENSANDBOX_CPU: str = "0.5"
    OPENSANDBOX_MEMORY: str = "384Mi"
    OPENSANDBOX_READY_TIMEOUT_SECONDS: int = 60
    #: 沙箱 TTL 在节点超时的基础上额外留出的清理余量（秒）。
    OPENSANDBOX_TTL_GRACE_SECONDS: int = 60
    #: 单次执行 stdout/stderr 落回工作流的最大字符数。
    OPENSANDBOX_MAX_OUTPUT_BYTES: int = 1024 * 1024
    #: 技能包上传到沙箱的总大小上限（字节）。
    OPENSANDBOX_MAX_UPLOAD_BYTES: int = 20 * 1024 * 1024

    # 工作流执行引擎：langgraph = LangGraph 调度器（默认）；native = 自研 asyncio DAG 调度器。
    # 两者对外接口与事件流等价（见 tests/workflow/test_langgraph_engine.py 的 parity 测试），
    # 该开关用于上线前灰度 / 回退。
    WORKFLOW_ENGINE: str = "langgraph"

    # 单进程内同时进行的运行数上限（DoS 防护，审计 #11）。
    # 一次运行会占住一个 asyncio 任务、可能长时间持有 SSE 连接与请求级 DB 会话，
    # 迭代节点还会再起若干子图 —— 不设上限时，一个账号连点几次「试运行」就能把
    # 进程压垮。超限的请求会得到 429 + 可读提示，而不是排队把服务拖死。
    # 注意这是**进程内**计数（与 _ACTIVE_RUNS 同一套前提）：多 worker 部署时
    # 实际上限 = 该值 × worker 数；跨进程的全局配额需要外部存储，属基础设施范畴。
    WORKFLOW_MAX_CONCURRENT_RUNS: int = 8

    # ── 运行分派（公开应用调用） ───────────────────────────────────────────
    # inline: 收到请求的进程自己执行（默认，等价于改造前）
    # queue : 只写一条「排队中」的运行记录 + 丢进 Redis 待办表，由 runtime-worker 执行
    # 任何 Redis/队列异常都会**自动回退到 inline**，不会让调用失败。
    RUN_DISPATCH: str = "inline"
    # 待办表（Redis Stream）与消费者组
    RUN_QUEUE_KEY: str = "wf:run:queue"
    RUN_QUEUE_GROUP: str = "wf-workers"
    RUN_QUEUE_CONSUMER_PREFIX: str = "worker"
    # 一次运行的事件日志（Redis Stream）：保留 2 小时 / 最多 2 万条
    RUN_EVENT_TTL_SECONDS: int = 7200
    RUN_EVENT_MAXLEN: int = 20000
    # 全局限额（跨副本）：同时执行的运行数，按租户计。0 = 跟随 WORKFLOW_MAX_CONCURRENT_RUNS
    RUN_ACTIVE_LIMIT: int = 0
    # worker 心跳：每 RUN_HEARTBEAT_INTERVAL 秒续一次，TTL 到期说明进程没了
    RUN_HEARTBEAT_INTERVAL: int = 20
    RUN_HEARTBEAT_TTL_SECONDS: int = 90

    # 工作流请求的**请求体大小上限**（字节，DoS 防护，审计 #11）。
    # 图的 DSL 整份来自请求体，一份几百 MB 的 JSON 在 parse_graph 之前就能把
    # worker 内存打满。只作用于 /api/v1/workflows 前缀 —— 知识库文档上传是同
    # 进程的 multipart，不能吃这个闸门。0 / 负数表示不限制。
    WORKFLOW_MAX_REQUEST_BODY_BYTES: int = 4 * 1024 * 1024

    # 运行类操作（整图运行 / 单节点试跑）的频率上限：每 (租户, 用户) 每分钟次数
    # （滑动窗口，DoS 防护，审计 #11）。这类操作会起子进程、打外部接口、写数据库，
    # 是最值得限速的一档。0 / 负数表示不限制。
    # 与 WORKFLOW_MAX_CONCURRENT_RUNS 同理是**进程内**计数：多 worker 时实际
    # 放行量 ≈ 该值 × worker 数。
    WORKFLOW_RUN_RATE_LIMIT_PER_MINUTE: int = 60
    # AI 编排会调用大模型并创建草稿，单独限流，避免一次连点烧掉大量 token。
    WORKFLOW_COPILOT_RATE_LIMIT_PER_MINUTE: int = 10

    # ── 工作流运行输入的用户上传资产 ──────────────────────────────────────
    # 文档 / 图片先上传成短期资产，运行输入里只传资产描述（asset://id），
    # 执行器再按 tenant + workflow 校验后从对象存储读取。这样运行请求体
    # 仍是小 JSON，不会把 4MB 的 DSL 闸门顶开。
    #: 单个上传文件上限（原始字节）。
    WORKFLOW_INPUT_MAX_BYTES: int = 20 * 1024 * 1024
    #: 上传接口的请求体上限（原始文件 + multipart 边界/字段开销）。
    WORKFLOW_INPUT_MAX_REQUEST_BYTES: int = 22 * 1024 * 1024
    #: 上传接口的限流：每 (租户, 用户) 每分钟次数。
    WORKFLOW_INPUT_UPLOAD_RATE_LIMIT_PER_MINUTE: int = 30
    #: 资产保留时长（小时）。运行中引用的资产必须在此之前使用；过期后
    #: 内容接口与执行器都会拒绝，并由后台任务清理对象存储。
    WORKFLOW_INPUT_ASSET_TTL_HOURS: int = 24
    #: 图片解码后的像素上限（防 decompression bomb）。
    WORKFLOW_INPUT_IMAGE_MAX_PIXELS: int = 40_000_000
    #: 图片重新编码后的目标上限；超过则逐级缩小，仍超过就报错。
    WORKFLOW_INPUT_IMAGE_OUTPUT_MAX_BYTES: int = 10 * 1024 * 1024
    #: 单个节点一次可复制进 OpenSandbox 的输入文件数量 / 总字节上限。
    #: 文件写入 /workspace/inputs/，变量里只保留元数据与沙箱内路径。
    WORKFLOW_INPUT_SANDBOX_MAX_FILES: int = 10
    WORKFLOW_INPUT_SANDBOX_MAX_BYTES: int = 20 * 1024 * 1024
    #: DOCX 解压后的总大小 / 条目数上限（防 zip bomb；不解压到磁盘）。
    WORKFLOW_INPUT_DOCX_MAX_UNCOMPRESSED_BYTES: int = 200 * 1024 * 1024
    WORKFLOW_INPUT_DOCX_MAX_ENTRIES: int = 2000

    # ── 钉钉 Stream 机器人通道（app/channels/dingtalk_worker）──────────────
    # 单条钉钉消息运行工作流后等待最终结果的最长时间；超时会停止运行并回复超时提示。
    DINGTALK_REPLY_TIMEOUT_SECONDS: int = 300
    # 单条钉钉文本的字符上限，超出直接拒绝，避免把超长内容塞进工作流运行。
    DINGTALK_MAX_INPUT_CHARS: int = 8000
    # 回复给钉钉的最大字符数，超出截断（钉钉会话 webhook 对消息体有大小限制）。
    DINGTALK_MAX_REPLY_CHARS: int = 15000
    # AI 卡片流式推送的最小间隔（秒）；太频繁会触发钉钉卡片接口限流。
    DINGTALK_CARD_UPDATE_INTERVAL_SECONDS: float = 1.5
    # 通道进程扫描新配置 / 刷新状态的间隔（秒）。
    DINGTALK_WORKER_POLL_SECONDS: float = 15.0
    # 心跳超过这个秒数视为通道进程未运行（状态展示为 offline）。
    DINGTALK_WORKER_STALE_SECONDS: int = 90

    # ── 飞书 Channel 机器人通道（app/channels/feishu_worker）────────────────
    # 单条飞书消息运行工作流后等待最终结果的最长时间；超时会停止运行并回复超时提示。
    FEISHU_REPLY_TIMEOUT_SECONDS: int = 300
    # 单条飞书文本的字符上限，超出直接拒绝。
    FEISHU_MAX_INPUT_CHARS: int = 8000
    # 回复给飞书的最大字符数，超出截断。
    FEISHU_MAX_REPLY_CHARS: int = 15000
    # 通道进程扫描新配置 / 刷新状态的间隔（秒）。
    FEISHU_WORKER_POLL_SECONDS: float = 15.0
    # 心跳超过这个秒数视为通道进程未运行（状态展示为 offline）。
    FEISHU_WORKER_STALE_SECONDS: int = 90

    # ── 通用渠道（app/services/app_channel_service.py）────────────────────
    # 企业微信 / 公众号 / 微信客服 / QQ 等平台共用，平台差异在适配器里。
    # 平台（公众号等）只给 5 秒应答，实际运行在后台任务里，这里限制等待时长。
    GENERIC_CHANNEL_REPLY_TIMEOUT_SECONDS: int = 300
    # 回给平台的最大字符数，超出截断。
    GENERIC_CHANNEL_MAX_REPLY_CHARS: int = 15000
    # 单条入站文本的字符上限，超出直接拒绝。
    GENERIC_CHANNEL_MAX_INPUT_CHARS: int = 8000
    # 连接型渠道 worker 扫描配置变更的间隔（秒）。
    GENERIC_CHANNEL_WORKER_POLL_SECONDS: float = 15.0
    # 心跳超过这个秒数视为 worker 未运行（面板展示为 offline）。
    GENERIC_CHANNEL_WORKER_STALE_SECONDS: int = 90

    # ── 扫码创建钉钉/飞书应用（锦上添花，可选）────────────────────────────
    # 临时会话放 Redis，状态接口现场轮询平台；只影响扫码入口，不影响手动填写。
    APP_CREDENTIAL_SESSION_TTL_SECONDS: int = 600
    # 传给钉钉/飞书注册接口的来源标识。
    APP_CREDENTIAL_REGISTRATION_SOURCE: str = "enjiu-mind"

    # ── 工作流应用会话记忆（有 LLM 节点的工作流默认启用）────────────────────
    # 系统级降级开关：关闭后不创建短期会话、不加载历史；不暴露给业务用户。
    WORKFLOW_LLM_HISTORY_ENABLED: bool = True
    # 全局携带最近多少轮（一轮 = 用户 + 助手）；节点级配置已移除。
    WORKFLOW_LLM_HISTORY_TURNS: int = 6
    # 历史总字符预算；超出后从最旧的一轮开始丢弃。
    WORKFLOW_LLM_HISTORY_MAX_CHARS: int = 8000

    # ── 长期记忆（调用 agent-engine 的 /v1/memory，集中管理）────────────────
    # 无开关：配置了 AGENT_ENGINE_URL 即始终生效（召回失败/未配置时自动降级）。
    AGENT_ENGINE_URL: str = ""
    # 平台令牌只从环境变量读取，不落库、不进 DSL。
    AGENT_ENGINE_TOKEN: str = ""
    # agent-engine 通常是内网服务：默认不走系统代理，避免本地代理把请求拦成 502。
    AGENT_ENGINE_TRUST_ENV: bool = False
    # 召回参数与超时；超时/不可用时降级为空记忆，不阻断运行。
    WORKFLOW_LONG_MEMORY_TOP_K: int = 5
    WORKFLOW_LONG_MEMORY_MIN_SCORE: float = 0.0
    # 低于该置信度的记忆只在存储里保留，不注入提示词（旧记忆无置信度按 1.0 处理）。
    WORKFLOW_LONG_MEMORY_MIN_CONFIDENCE: float = 0.5
    # 管理类调用（列表/删除/冲突处理）的默认超时。
    WORKFLOW_LONG_MEMORY_TIMEOUT_S: float = 5.0
    # 召回在对话主链路上，预算要短；写记忆在后台任务里，可以等久一点。
    WORKFLOW_LONG_MEMORY_RECALL_TIMEOUT_S: float = 2.0
    WORKFLOW_LONG_MEMORY_WRITE_TIMEOUT_S: float = 10.0
    # 召回熔断：连续失败达到次数后暂停召回一段时间，避免每轮都等满超时。
    WORKFLOW_LONG_MEMORY_BREAKER_FAILURES: int = 5
    WORKFLOW_LONG_MEMORY_BREAKER_OPEN_S: float = 30.0
    # 召回结果短缓存（同一用户/任务/查询）；0 表示关闭。
    WORKFLOW_LONG_MEMORY_CACHE_TTL_S: float = 60.0
    # 抽取/分类/槽位归一化由 agent-engine 通用记忆内核负责，enjiu-mind 不再配置抽取模型。
    # Mem0 的 agent_id 命名空间：全项目统一一份长期记忆。
    WORKFLOW_LONG_MEMORY_NAMESPACE: str = "enjiu-mind"
    # 独立平台记忆服务（agent-engine-memory）：任务/工作流/文档共用。
    # 空则回退 WORKFLOW_LONG_MEMORY_ENGINE_URL / AGENT_ENGINE_URL（旧部署兼容）。
    MEMORY_ENGINE_URL: str = ""
    MEMORY_ENGINE_TOKEN: str = ""
    MEMORY_ENGINE_NAMESPACE: str = "enjiu-mind"
    # 旧字段保留给未迁移的部署；新部署只需配置 MEMORY_ENGINE_*。
    WORKFLOW_LONG_MEMORY_ENGINE_URL: str = ""
    WORKFLOW_LONG_MEMORY_ENGINE_TOKEN: str = ""

    REDIS_HOST: str = "127.0.0.1"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0
    REDIS_PASSWORD: str = ""

    # Celery：默认复用 REDIS_* 配置，broker 与 result backend 各占一个独立 db
    CELERY_BROKER_URL: str = ""
    CELERY_RESULT_BACKEND: str = ""
    CELERY_BROKER_DB: int = 1
    CELERY_BACKEND_DB: int = 2
    # 单个解析任务的硬/软超时（秒）。软超时先抛异常好让任务把失败原因写库
    CELERY_TASK_TIME_LIMIT: int = 1800
    CELERY_TASK_SOFT_TIME_LIMIT: int = 1500
    # Redis broker 的消息重投时间，必须大于 CELERY_TASK_TIME_LIMIT，
    # 否则长任务还在跑就会被重复投递给另一个 worker
    CELERY_VISIBILITY_TIMEOUT: int = 3600
    # 同一个导入任务最多被投递执行几次（worker 被杀后由 broker 重投，用它兜住崩溃循环）
    IMPORT_TASK_MAX_ATTEMPTS: int = 3
    # Celery 队列拆分：导入任务与维护任务分开，长导入不再堵住 URL 同步/清理。
    # 部署时按队列各起一个 worker（见 deploy/entrypoint.sh）。
    CELERY_IMPORT_QUEUE: str = "imports"
    CELERY_MAINTENANCE_QUEUE: str = "maintenance"
    CELERY_IMPORT_CONCURRENCY: int = 2
    CELERY_MAINTENANCE_CONCURRENCY: int = 1

    # 文档解析模型（docling 经 HuggingFace Hub 下载）
    # 镜像站地址，留空则走官方 huggingface.co
    HF_ENDPOINT: str = ""
    # 公式识别默认关闭：多数课程文档不需要公式，开启会明显增加解析时间；
    # 需要公式的部署可通过环境变量打开。
    DOCUMENT_FORMULA_ENRICHMENT: bool = False
    # PDF 逐页文本层检测：每一页都看，某页可提取字符少于该阈值就视为
    # “需要 OCR 的页”。只要存在这种页，就开启 OCR；docling 会在有文本层的
    # 页继续使用文本层，只对缺文字的页/区域做 OCR。
    PDF_PAGE_TEXT_MIN_CHARS: int = 20
    # 模型缓存根目录，按操作系统二选一。留空则用 HF 默认的 ~/.cache/huggingface
    DOCLING_MODEL_ROOT_WIN: str = ""
    DOCLING_MODEL_ROOT_LINUX: str = ""

    # 音频转写（FunASR，达摩院 Paraformer；模型默认从 ModelScope 下载）
    # ASR 主模型。paraformer-zh 是中文通用模型，自带字级时间戳
    FUNASR_MODEL: str = "paraformer-zh"
    # 高级档 ASR 模型，对应前端「ASR 精度 = 高级」。留空则与标准档同模型。
    # SenseVoiceSmall 是 FunASR 在 CPU 上的高精度多语种模型，对方言和专业词更稳；
    # 它不产字级时间戳，FunASR 会退化成按 VAD 段给起止时间（粒度约等于
    # FUNASR_VAD_MAX_SEGMENT_MS），播放定位仍然可用，只是不如标准档精细。
    # 该档模型加载或推理失败时会自动回落到 FUNASR_MODEL，不会让导入任务失败
    FUNASR_MODEL_ADVANCED: str = "iic/SenseVoiceSmall"
    # 说话人识别（声纹聚类）模型，对应前端「说话人识别」开关。留空则该开关不生效
    FUNASR_SPK_MODEL: str = "cam++"
    # VAD 模型：长音频先切段再识别，留空则整段送进模型，长音频会爆内存
    FUNASR_VAD_MODEL: str = "fsmn-vad"
    # 标点恢复模型，留空则转写结果没有标点
    FUNASR_PUNC_MODEL: str = "ct-punc"
    # 模型仓库：ms = ModelScope（达摩院自家，国内直连），
    # hf = HuggingFace（走上面的 HF_ENDPOINT 镜像）
    FUNASR_HUB: str = "ms"
    # 模型缓存根目录，按操作系统二选一。留空则用默认位置 ~/.cache/modelscope
    # 实际落盘在 <root>/models/<仓库名>/snapshots/master
    FUNASR_MODEL_ROOT_WIN: str = ""
    FUNASR_MODEL_ROOT_LINUX: str = ""
    # 推理设备：cpu / cuda:0
    FUNASR_DEVICE: str = "cpu"
    # 推理占用的 CPU 线程数
    FUNASR_NCPU: int = 4
    # VAD 切出的单段最长时长（毫秒），越大越吃内存
    FUNASR_VAD_MAX_SEGMENT_MS: int = 30000

    # 视频导入。极速模式只做语音转写，深度模式额外用 FFmpeg 间隔抽帧
    # ffmpeg 可执行文件路径。留空则先找 PATH 上的 ffmpeg，
    # 再回落到 imageio-ffmpeg 自带的静态二进制
    FFMPEG_BINARY: str = ""
    # 深度模式的抽帧间隔（秒）
    VIDEO_FRAME_INTERVAL: int = 2
    # 单个视频最多抽多少帧，兜住长视频把磁盘写满
    VIDEO_FRAME_MAX_COUNT: int = 600
    # 抽出的帧按宽度缩放到多少像素，0 表示保持原分辨率
    VIDEO_FRAME_WIDTH: int = 960
    # 探测时长 / 抽帧的子进程超时（秒）
    FFMPEG_TIMEOUT: int = 1800

    # 音频向量化：转写结果按时间轴分块 -> bge-m3 转向量 -> 写入 Milvus。
    # 检索命中后前端用记录上的 start_ms 定位播放点
    # 总开关。关掉则只做转写，不写向量库
    AUDIO_INDEX_ENABLED: bool = True
    # 分块的默认时间间隔 / 重叠（秒）。导入向导传了 timeInterval / overlapTime 就用向导的
    AUDIO_CHUNK_INTERVAL_SEC: int = 30
    AUDIO_CHUNK_OVERLAP_SEC: int = 5
    # 单块正文的字数上限，0 表示不限。块越长检索定位越糊
    AUDIO_CHUNK_MAX_CHARS: int = 1000

    # 本地部署的 bge-m3 向量服务地址（走 OpenAI 兼容的 /embeddings 接口）。
    # 这是「本地部署」这条路径唯一的地址出处：模型中心新增一个本地向量模型时，
    # 默认就把这个地址带进表单（见 model_catalog 的 local_api_base_placeholder），
    # 用户不用填、也改不了；全局共享、拿不到知识库上下文的调用方（静态本体的概念
    # 向量、概念对齐、宏观洞察图谱）也固定用它。换机器 / 换端口只改这一项
    # （环境变量同名），不用改代码。
    LOCAL_EMBEDDING_API_BASE: str = "http://82.156.46.86:8080/v1"

    # 向量化用哪套服务**只来自「模型中心 → 向量模型」登记的记录**（本地部署那条
    # 则用上面的地址），下面几项不是它的第二来源，也没有环境变量兜底：
    # 入库结果里没解析到向量模型时展示的模型名
    EMBEDDING_MODEL: str = "bge-m3"
    # 向量维度，必须与模型一致（bge-m3 是 1024），建集合时写进 schema
    EMBEDDING_DIM: int = 1024
    # 单次请求带几条文本；请求超时（秒）。
    # ⚠️ 本地那台 TEI 默认 --max-client-batch-size=4，超过就整批 422，
    # 用本地模型时要把它压到 4 以内（见 .env）
    EMBEDDING_BATCH_SIZE: int = 16
    EMBEDDING_TIMEOUT: int = 60
    # 单批失败后的重试次数与退避基数（秒）。网络抖动 / 5xx 重试；
    # 422/413 这类“批量太大”的错误会自动把批次对半拆开重发。
    EMBEDDING_MAX_RETRIES: int = 2
    EMBEDDING_RETRY_BACKOFF_SECONDS: float = 1.0
    # 本地 TEI 默认 max-client-batch-size=4；命中本地地址时自动压到安全批量。
    EMBEDDING_LOCAL_BATCH_SIZE: int = 4
    # 进程内向量缓存条数（按模型 + 文本哈希）。0 表示关闭。
    # 重复导入 / 语义切分重复遇到同一段文字时不再重复调用向量服务。
    EMBEDDING_CACHE_MAX_ITEMS: int = 1024

    # 向量库（Milvus）。留空则跳过向量化
    MILVUS_URI: str = ""
    # 鉴权：standalone 用 "用户名:密码"，Zilliz Cloud 用 API Key。不鉴权则留空
    MILVUS_TOKEN: str = ""
    MILVUS_DB: str = "default"
    MILVUS_COLLECTION: str = "audio_segments"
    # 向量距离度量，bge-m3 用余弦
    MILVUS_METRIC_TYPE: str = "COSINE"
    MILVUS_TIMEOUT: int = 30
    # 单次 insert 的条数
    MILVUS_INSERT_BATCH_SIZE: int = 200

    # 视频向量化：语音转写的文案 +（开了画面理解时）画面描述，都按时间轴分块后
    # 用 bge-m3 转成向量写进 Milvus，与音频同一个集合，靠 media_type /
    # content_kind 两个字段区分。检索命中后前端用记录上的 start_ms 定位播放点
    # 总开关。关掉则视频只产出 Markdown，不写向量库
    VIDEO_INDEX_ENABLED: bool = True

    # 画面理解：深度模式（文案 + 画面）会把抽出的帧交给厂商的在线多模态模型
    # 描述成文字，再按文本走 bge-m3。用哪家、以及该家下的哪个模型都由向导传下来
    # （advanced.vlmVendor / advanced.vlmModel），下面这两项只是向导没传时的默认值
    # 默认厂商：qwen / zhipu / doubao
    VLM_VENDOR: str = "qwen"
    # 同一个时间窗口内的帧合成一次多图请求，一次最多带几帧。
    # 帧越多越贵，也越容易超厂商的图片数与 token 上限；超出则在窗口内均匀取样
    VLM_MAX_FRAMES_PER_CALL: int = 4
    # 单个视频最多做多少次画面理解调用，兜住长视频把账单打爆。
    # 超出后剩余窗口不再做画面理解，只保留文案（会在 Markdown 里留一条提示）
    VLM_MAX_CALLS_PER_VIDEO: int = 200
    # 画面去重：相邻时间窗口的画面几乎没变化时跳过视觉调用（静态 PPT / 白板）。
    # 阈值是 64 位感知哈希的汉明距离，越小越严格；0 表示完全相同才算重复。
    VIDEO_FRAME_DEDUP_ENABLED: bool = True
    VIDEO_FRAME_SIMILARITY_THRESHOLD: int = 5
    # 单次请求超时（秒）、单次回答的 token 上限
    VLM_TIMEOUT: int = 120
    VLM_MAX_TOKENS: int = 2048
    # 单个窗口失败重试几次（网络抖动很常见），用完还失败就跳过这个窗口
    VLM_MAX_RETRIES: int = 2
    # 画面描述的提示词。要的是能被检索命中的客观描述，不是文学化解说
    VLM_PROMPT: str = (
        "这是同一段视频里按时间顺序抽取的若干帧画面。"
        "请用中文客观描述画面中的关键信息：出现的文字（板书、字幕、PPT 标题与要点）、"
        "图表的结构与数据、演示的操作步骤、场景与人物动作。"
        "只描述看得见的内容，不要推测、不要评价，不要提到帧号或图片张数。"
        "控制在 200 字以内。"
    )

    # 各厂商的密钥 / 模型 / 接口地址。地址留空则用 vlm_client.VENDORS 里内置的官方地址
    VLM_QWEN_API_KEY: str = ""
    VLM_QWEN_MODEL: str = "qwen-vl-max-latest"
    VLM_QWEN_API_BASE: str = ""
    VLM_ZHIPU_API_KEY: str = ""
    VLM_ZHIPU_MODEL: str = "glm-4v-plus"
    VLM_ZHIPU_API_BASE: str = ""
    VLM_DOUBAO_API_KEY: str = ""
    # 豆包填的是控制台里推理接入点的 ID（形如 ep-2024xxxx），没有通用模型名
    VLM_DOUBAO_MODEL: str = ""
    VLM_DOUBAO_API_BASE: str = ""
    # 腾讯混元（走 TokenHub 的 OpenAI 兼容端点，地址留空则用 vlm_client 里内置的那个）。
    # 配图理解那条链路只从服务端取凭据（向导只带模型名），所以要在这里配 API_KEY
    VLM_HUNYUAN_API_KEY: str = ""
    VLM_HUNYUAN_MODEL: str = "hy-vision-2.0-instruct"
    VLM_HUNYUAN_API_BASE: str = ""
    # 硅基流动（https://api.siliconflow.cn/v1）。这里填的必须是**多模态**模型名
    # （VL/VLM 系列，如 Qwen/Qwen3-VL-32B-Instruct），纯文本模型不认图片输入
    VLM_SILICONFLOW_API_KEY: str = ""
    VLM_SILICONFLOW_MODEL: str = "Qwen/Qwen3-VL-32B-Instruct"
    VLM_SILICONFLOW_API_BASE: str = ""

    # 文档 / 图片向量化：解析出的 Markdown 正文按导入向导的切分策略分块，
    # 用 bge-m3 转成向量写进 Milvus（与音视频同一个集合，media_type 记
    # document / image）。图片的正文全部来自 OCR，content_kind 记 ocr
    # 总开关。关掉则文档只解析成 Markdown，不写向量库
    DOCUMENT_INDEX_ENABLED: bool = True
    # 向导没传时的默认分块参数：
    # 正文块最大字数 / 表格块最大字数。
    DOCUMENT_CHUNK_MAX_CHARS: int = 512
    # 表格子块预算：表格优先整表一块（表头 + 全部行），超过这个预算才按行切。
    # 4000 是检索粒度和模型上下文的折中：中等表格通常能整块放下，大表按行切
    # 后用父子检索展开整表父块。
    DOCUMENT_TABLE_CHUNK_MAX_CHARS: int = 4000
    # 同时按 UTF-8 字节数限制表格子块。Milvus 的 VARCHAR 上限是 8192 字节，
    # 中文约 3 字节/字，只按 4000 字符切会让纯中文表格在入库前被截断。
    # 与字符上限同时生效，两者谁先到就用谁。
    DOCUMENT_TABLE_CHUNK_MAX_BYTES: int = 8192
    # auto 策略的判定口径：表格字占比达到该值、且正文比表格少时，
    # 优先走结构/表格切分，不额外做语义向量分析
    AUTO_STRATEGY_TABLE_RATIO: float = 0.7
    # 正文少于这个字数时，语义切分收益不足以抵消多一轮向量化的成本
    AUTO_STRATEGY_MIN_PROSE_CHARS: int = 3000
    # 短于这个字数的块并进相邻块，而不是丢掉——短不等于噪声，按字数丢会连
    # 「## 术语 / API：应用接口」这种短小节和文档结尾一起丢掉。只有「只剩标题、
    # 没有正文」的块才真的丢（那是结构性判断，见 text_chunker）
    # 0 表示不做这一步合并
    DOCUMENT_CHUNK_MIN_CHARS: int = 15

    # 语义切分要不要用向量找语义边界（关掉 = 回到「按结构 + 目标字数打包」的老行为）。
    # 开着的话每篇文档会多做一轮向量化：导入变慢；向量模型若来自第三方厂商，
    # 这一轮同样按量计费。这是出问题时能一键切回去的开关，不需要发版
    SEMANTIC_CHUNK_EMBEDDING: bool = True
    # 语义边界的分析粒度：相邻段落攒够这个字数才算一个分析单元。
    # 太小会让「如下表所示。」这类过渡句单独成单元——它与上下文天然低相似，
    # 会被误判成语义落差而切出假边界
    SEMANTIC_CHUNK_MIN_UNIT_CHARS: int = 30
    # 语义切分允许的最小块长：切开后两侧都不短于此值。
    # 没有这道闸门时，高灵敏度会把文档切成一堆百字碎片，检索反而更差
    SEMANTIC_CHUNK_MIN_CHUNK_CHARS: int = 120
    # 语义边界分析最多处理多少个单元。超长文档的单元数是几千级，
    # 每个单元都要算一次向量；超过上限时直接回落结构切分，避免导入被拖成
    # 几百次向量请求。0 表示不限制。
    SEMANTIC_CHUNK_MAX_UNITS: int = 1200

    # 文档配图的文字提取。docling 只在「整个文件就是一张图」时才 OCR，
    # 文档内部插的图（PDF 里嵌的图、Word/PPT 里贴的截图）里的字它不会放进正文，
    # 所以解析后对落盘的配图单独跑一遍 OCR，认出的文字并进正文一起检索。
    # 引擎是 RapidOCR（ONNXRuntime + PP-OCRv6），模型纯离线、不花钱
    # 总开关。关掉则只把配图原样提取出来，不认字
    PICTURE_OCR_ENABLED: bool = True
    # 按当前平台读取 *_WIN / *_LINUX；都为空但 DOCLING_MODEL_ROOT 已配置时，
    # 自动使用 <root>/rapidocr，不回落到 rapidocr 包内的默认目录。
    PICTURE_OCR_MODEL_DIR_WIN: str = ""
    PICTURE_OCR_MODEL_DIR_LINUX: str = ""
    # 识别结果的置信度下限，低于这个分数的文字片段丢掉
    PICTURE_OCR_MIN_SCORE: float = 0.6
    # 宽或高小于这个像素的图直接跳过：图标、分隔线、项目符号占了配图的大头
    PICTURE_OCR_MIN_PIXELS: int = 80
    # 单篇文档最多认多少张图，兜住几百页 PDF 把解析时间拖爆
    PICTURE_OCR_MAX_IMAGES: int = 200
    # 单篇文档最多提取并保存多少张配图。0 表示不限制；默认与 OCR 上限一致，
    # 避免图片型 PDF 把存储和上传时间撑大。
    DOCUMENT_MAX_PICTURES: int = 200

    # 配图深度理解：在 OCR 取字之外，再调多模态厂商 API 理解图片内容。
    # 由导入向导开启才做（解析策略 -> 视觉 -> 启用深度识图，可多选方式）：
    # visual_semantic 描述图画了什么、chart_data 把图表还原成表格。
    # 厂商、模型与密钥复用上面的 VLM_* 配置（和视频画面理解同一套）
    # 单篇文档最多调用多少次（张数 × 勾选的模式数），兜住 API 账单
    PICTURE_VLM_MAX_CALLS: int = 50

    # 检索 / RAG（Haystack 流水线，见 app/haystack）
    # 一次检索返回多少条
    RAG_TOP_K: int = 5
    # 检索最低相似度：低于该值的命中直接丢弃，否则「无命中兜底」永远不可达
    # （实测无关问题也能拿到 0.32~0.38 的余弦，相关命中普遍 >= 0.7）
    RAG_MIN_SCORE: float = 0.45
    # 作答用的大模型：只认「模型中心 → 深度思考」登记的记录（地址与密钥都取记录里
    # 用户填的值），不再有环境变量兜底，所以不再需要 RAG_LLM_VENDOR 这类厂商开关
    # 指定用哪条登记的记录（按模型名匹配）；留空则用该用途下标记为默认的那条
    RAG_LLM_MODEL: str = ""
    RAG_MAX_TOKENS: int = 1024
    RAG_TIMEOUT: int = 120
    # 混合检索：向量（dense）+ BM25（sparse）两路各召回这么多条，再按 RRF 融合。
    # 关掉后仍按纯向量检索，行为与升级前一致
    RAG_HYBRID_ENABLED: bool = True
    RAG_HYBRID_CANDIDATE_K: int = 50
    # 重排：可选的「锦上添花」环节。地址 / 模型留空即不启用；超时、非 2xx、
    # 响应格式不对、分数非法等任何失败都回退到 RRF 融合顺序，绝不让检索报错
    RAG_RERANK_ENABLED: bool = True
    RAG_RERANK_API_URL: str = ""
    RAG_RERANK_API_KEY: str = ""
    RAG_RERANK_MODEL: str = ""
    RAG_RERANK_TIMEOUT: float = 8.0
    # 最多把多少条融合候选送去重排（最终仍只返回 top_k 条）
    RAG_RERANK_TOP_N: int = 20
    # 音视频转写命中后的块内句级定位：字面分达到快路径阈值就直接采用；
    # 否则用当前知识库的向量模型比较块内候选句，选出语义最相关的一句。
    # 画面描述块（content_kind=visual）不参与这一步。
    RAG_SENTENCE_ALIGN_SEMANTIC_ENABLED: bool = True
    RAG_SENTENCE_ALIGN_LEXICAL_FAST_SCORE: float = 0.55
    RAG_SENTENCE_ALIGN_SEMANTIC_MIN_SCORE: float = 0.5
    RAG_SENTENCE_ALIGN_SEMANTIC_MARGIN: float = 0.1

    # 原文档存储适配器（app/services/storage）：local=本地磁盘（默认零依赖），
    # minio=自建 MinIO/S3（私有化交付）。业务层只依赖 BaseStorage，切换无需改代码
    STORAGE_TYPE: str = "local"
    # local 驱动的根目录（空则沿用 UPLOAD_DIR；存量 uploads/kb_* 布局不受影响）
    STORAGE_LOCAL_ROOT: str = ""
    # minio 驱动连接信息（endpoint 不带 scheme，如 192.168.1.10:9000）
    STORAGE_MINIO_ENDPOINT: str = ""
    STORAGE_MINIO_ACCESS_KEY: str = ""
    STORAGE_MINIO_SECRET_KEY: str = ""
    STORAGE_MINIO_BUCKET: str = "enjiu-knowledge"
    # 是否走 HTTPS 访问 MinIO（内网自建一般是 False）
    STORAGE_MINIO_SECURE: bool = False
    # 未知长度流式上传的分片大小（字节）
    STORAGE_MINIO_PART_SIZE: int = 16 * 1024 * 1024
    # minio 模式下解析/播放用的本地缓存目录（下载一次反复复用）
    # 刻意放在 parsed/ 命名空间之外：解析产物本身也走对象存储，缓存坐在里面易混淆
    STORAGE_CACHE_DIR: str = ".cache/parsed"
    # 解析期间的本地临时工作目录根（空则用系统 temp 下的 enjiu-mind-parsed）。
    # 解析管线只认本地 Path，产物落齐后整目录上传到对象存储并删除该目录
    PARSED_WORK_ROOT: str = ""

    # 智能问答（多模态 RAG 流式接口，见 app/services/rag_chat_service.py）
    # 注入 prompt 的历史轮数（一轮 = 一问一答，超出的旧轮次丢弃）
    RAG_CHAT_HISTORY_TURNS: int = 6
    # prompt 总字符预算：先保证 system + 本轮资料 + 本轮问题，剩余空间才填历史
    RAG_CHAT_PROMPT_MAX_CHARS: int = 16000
    # 单条历史消息写入 prompt 时的截断长度
    RAG_CHAT_HISTORY_MESSAGE_MAX_CHARS: int = 2000
    # 首条问题生成会话标题时的截断长度
    RAG_CHAT_TITLE_MAX_CHARS: int = 40
    # 服务进程中断后，超过该分钟数仍为 streaming 的消息按失败对账
    RAG_CHAT_STALE_STREAM_MINUTES: int = 10
    # 多轮检索查询改写：off=关闭 / heuristic=疑似追问才改写 / always=有历史就改写
    RAG_QUERY_REWRITE_MODE: str = "heuristic"
    # 改写复用「深度思考」默认模型时首字延迟可达数秒，超时留足；失败只回退原问题
    RAG_QUERY_REWRITE_TIMEOUT: float = 10.0
    RAG_QUERY_REWRITE_MAX_TOKENS: int = 128
    # 改写时参考最近多少轮有效问答
    RAG_QUERY_REWRITE_MAX_TURNS: int = 3
    # 可选的专用改写模型（模型中心 id）；0 表示复用作答模型
    RAG_QUERY_REWRITE_MODEL_ID: int = 0
    # 引用源 snippet 的展示截断长度（字符）
    RAG_CHAT_SNIPPET_CHARS: int = 500
    # 引用源表格预览：保留表头 + 前 N 行，按整行边界截断（不截在行中间）
    RAG_CHAT_TABLE_PREVIEW_ROWS: int = 5
    RAG_CHAT_TABLE_PREVIEW_CHARS: int = 1200
    # 送给模型的单条参考资料预算；多条来源时在总 prompt 预算内动态均分。
    # 表格按行边界截断，并在资料块里标注未展示的行数
    RAG_CHAT_SOURCE_CHARS: int = 3000
    # ── 文档智能体（agent-engine）────────────────────────────────────────────
    # 关闭时文档问 AI 继续走现有 RAG；开启后先尝试智能体，失败自动降级。
    AGENT_ENGINE_ENABLED: bool = False
    AGENT_ENGINE_URL: str = ""          # 例如 http://127.0.0.1:9000
    AGENT_ENGINE_TOKEN: str = ""        # agent-engine 的 X-Engine-Token
    AGENT_ENGINE_AGENT_ID: str = "document-analyst"
    AGENT_ENGINE_TIMEOUT_SECONDS: float = 180.0
    # ── 通用任务智能体（与文档智能体分开）─────────────────────────────────────
    # 通用任务需要 shell/文件工具，不能复用 disable_shell_tools=true 的文档引擎。
    # 优先使用独立任务引擎；未配置时回落到租户引擎，但该引擎必须自带 task-agent。
    AGENT_TASK_ENABLED: bool = False
    AGENT_TASK_ENGINE_URL: str = ""      # 例如 http://127.0.0.1:9002
    AGENT_TASK_ENGINE_TOKEN: str = ""
    COLLAB_REPO_RUNNER_IMAGE: str = ""
    COLLAB_REPO_MODEL_URL: str = ""
    COLLAB_REPO_MODEL_NAME: str = ""
    COLLAB_REPO_MODEL_TOKEN: str = ""
    COLLAB_REPO_GITHUB_APP_ID: str = ""
    COLLAB_REPO_GITHUB_APP_KEY_FILE: str = ""
    AGENT_TASK_AGENT_ID: str = "task-agent"
    # 独立 Team 引擎（与普通任务引擎隔离）；未配置时团队模式不可用。
    AGENT_TEAM_ENGINE_URL: str = ""      # 例如 http://127.0.0.1:9004
    AGENT_TEAM_ENGINE_TOKEN: str = ""
    AGENT_TEAM_AGENT_ID: str = "team-agent"
    # Team 任务并发上限；0=不限。
    AGENT_TEAM_MAX_ACTIVE_PER_USER: int = 2
    AGENT_TEAM_MAX_ACTIVE_PER_TENANT: int = 0
    #: 非 DeepSeek 成员的 provider 映射，格式 vendor=provider,vendor2=provider2。
    #: provider 必须是 Team 引擎 models.providers 里已配置的路由。
    AGENT_TEAM_PROVIDER_MAP: str = ""
    #: 未手动选成员时，是否根据任务内容自动判断并组队。
    AGENT_TEAM_AUTO_ENABLED: bool = True
    AGENT_TEAM_AUTO_TIMEOUT_S: float = 60.0
    AGENT_TASK_TIMEOUT_SECONDS: float = 900.0
    # 过期租约回收：进程崩溃后由其他 worker 周期接管，避免任务永久停在 running
    AGENT_TASK_WATCHDOG_INTERVAL_SECONDS: float = 30.0
    AGENT_TASK_WATCHDOG_BATCH_SIZE: int = 50
    # 任务配额默认值（0=不限）；可在 agent_task_quota_policies 按租户/用户覆盖
    AGENT_TASK_QUOTA_ENABLED: bool = True
    AGENT_TASK_QUOTA_MAX_CONCURRENT_RUNS: int = 0
    AGENT_TASK_QUOTA_RUNS_PER_DAY: int = 0
    AGENT_TASK_QUOTA_TOKENS_PER_DAY: int = 0
    AGENT_TASK_QUOTA_CREATES_PER_MINUTE: int = 0
    # 任务操作审计（创建/停止/审批/工具调用/产物下载）
    AGENT_TASK_AUDIT_ENABLED: bool = True
    # 任务智能体的网页搜索/读取能力（Key 只放后端，引擎通过工具网关回调）
    AGENT_WEB_SEARCH_PROVIDER: str = ""      # tavily | serper；空=未配置
    AGENT_WEB_SEARCH_API_KEY: str = ""
    AGENT_WEB_SEARCH_ENDPOINT: str = ""
    AGENT_WEB_SEARCH_TIMEOUT_SECONDS: float = 15.0
    AGENT_WEB_SEARCH_CACHE_TTL_SECONDS: int = 300
    AGENT_WEB_FETCH_TIMEOUT_SECONDS: float = 15.0
    AGENT_WEB_FETCH_MAX_BYTES: int = 2 * 1024 * 1024
    AGENT_WEB_FETCH_ALLOW_PRIVATE_HOSTS: bool = False
    # MCP 工具调用超时（经由任务工具网关调用已注册的 MCP Server）
    AGENT_MCP_CALL_TIMEOUT_SECONDS: float = 60.0
    # agent-engine 调用后端文档工具时携带的令牌；为空时只允许本机调用
    AGENT_TOOL_TOKEN: str = ""
    # agent-engine 任务引擎调用后端任务工具（kb_search 等）时携带的令牌；
    # 与文档工具分开，避免任务引擎拿到文档工具的调用权
    AGENT_TASK_TOOL_TOKEN: str = ""
    # SSE 心跳间隔（秒）：LLM 首字延迟较久时保住中间代理不掐连接
    CHAT_SSE_HEARTBEAT_SECONDS: int = 15
    # 媒体端点 query token 的有效时长（秒）。独立于登录 JWT：播放地址会出现在
    # 前端 <video src> 里，短时效把暴露面压到最小；默认 30 分钟
    CHAT_MEDIA_TOKEN_EXPIRE_MINUTES: int = 30

    # 内容总结与知识点提炼：导入任务完成解析与向量化后，后置任务用大模型为
    # 每份文档 / 音视频生成摘要与核心知识点，写进任务行（可空列）。失败只记
    # 日志与 result 摘要，绝不影响向量化主流程与任务的成功状态。
    # 服务端总开关。关掉后所有任务跳过总结（不出错，列为空）
    SUMMARY_ENABLED: bool = True
    # 送大模型的正文截断（字符）：总结不需要全文，长文档 / 长转写截到这个量
    SUMMARY_MAX_INPUT_CHARS: int = 12000
    # 单次调用超时（秒）与失败重试次数
    SUMMARY_TIMEOUT: int = 180

    # ── 浏览器插件安装与连接 ─────────────────────────────────────────────────
    # 商店上架后填固定扩展 ID（本地开发可在 chrome://extensions 查看）
    BROWSER_EXTENSION_ID: str = ""
    BROWSER_EXTENSION_CHROME_STORE_URL: str = ""
    BROWSER_EXTENSION_EDGE_STORE_URL: str = ""

    # ── 智能专题（自动归纳）────────────────────────────────────────────────
    # 导入批次结束后按文档画像自动聚类；失败/未启用只影响专题视图，不影响导入。
    TOPIC_ENABLED: bool = True
    #: 至少多少篇文档才形成一个专题；不足的进入「未归类」
    TOPIC_MIN_DOCS: int = 2
    #: 文档与专题中心的余弦相似度阈值；越低越容易归入现有专题
    TOPIC_SIMILARITY_THRESHOLD: float = 0.78
    #: 一个知识库最多保留的自动专题数；超出后小的簇归入未归类
    TOPIC_MAX_TOPICS: int = 30
    #: 送去向量化的文档画像最大字符数
    TOPIC_PROFILE_MAX_CHARS: int = 1600
    #: 批次完成后延迟多久整理（秒），给概览/地图留出落地时间
    TOPIC_JOB_DELAY_SECONDS: int = 20

    # 调用大模型时是否沿用系统代理（HTTP_PROXY / HTTPS_PROXY / NO_PROXY 等）。
    #
    # **默认关闭**，这是踩坑换来的：httpx 默认会读环境里的代理变量，
    # 而多数本地代理会把 SSE 响应攒起来再转发 —— 表现是流式接口一个字都收不到，
    # 攒到代理自己的超时（实测 60 秒）才断开，然后我们只能退回一次性请求，
    # 用户看到的仍是「等一分多钟才整段出现」。
    #
    # 模型服务多数是国内端点（百炼、智谱、火山…），直连即可；
    # 需要经代理访问境外模型（OpenAI 等）时把这项打开。
    LLM_TRUST_ENV: bool = False
    SUMMARY_MAX_RETRIES: int = 1
    # 知识点数量上限（防模型罗列过多，超出截断）。必须与提示词里的
    # “3-6 条、最多 N 条”同一口径；调大只影响截断上限，不强制模型多写。
    SUMMARY_MAX_KEY_POINTS: int = 8

    # 知识图谱（KG）构建：导入向导勾选「构建知识图谱」后，解析与向量化完成的
    # 文档正文会再交给大模型抽产教融合实体与关系，写进图存储。整条链路是
    # 可选后置任务：任何失败只记日志与任务结果，绝不影响向量化主流程。
    # 服务端总开关。关掉后向导的 enable_kg 一律按未开启处理（不出错）
    KG_BUILD_ENABLED: bool = True
    # 产教融合知识图谱（app/services/knowledge_graph，新架构）
    # 图存储固定用 Neo4j（见 NEO4J_URI）；图库连不上时相关任务如实失败，不再降级
    # 组织类型取值（逗号分隔）。
    # 默认给的是学校场景；企业可以改成 company,division,department,project。
    # 只在「新建组织」时做软白名单校验，已有数据的 unit_type 不受影响。
    ORG_UNIT_TYPES: str = "college,department,class,team"

    # 向量对齐桥梁阈值：知识点与标准概念的余弦相似度 >= 该值才建 RESOLVED_TO。
    #
    # 0.85 是当年拍的值，对 bge-m3 明显偏高：实测 30 条真实课程知识点里只有 3 条过阈，
    # 而语义正确但措辞不同的文本普遍落在 0.68~0.89（「掌握Java语言的面向对象编程能力」
    # → 面向对象编程 = 0.81）。0.70 是实测出来的：正例通过 27/30，16 条反例（含「熟悉软件
    # 开发全流程」这类擦边话，最高 0.668）一条都不误命中 —— 两个分布之间就这点空档。
    # 标定脚本 D:\python_workspace\_enjiu-verify\align_threshold_calibration.py，
    # 换向量模型或换语料后重跑一遍再定。
    KGRAPH_ALIGN_THRESHOLD: float = 0.70

    # 概念向量索引：对齐时不再「每条文本 × 每个概念」硬算余弦，而是把全部概念
    # 向量归一化成一个矩阵缓存起来，一次矩阵乘出 top-k。词表发布 / 晋升后显式
    # 失效；跨进程靠 TTL 兜底（秒）。
    KGRAPH_VECTOR_INDEX_TTL: float = 60.0
    KGRAPH_VECTOR_INDEX_TOP_K: int = 3
    # ── 全局宏观洞察图谱引擎（Global GraphRAG，app/services/global_graph，
    # 与微观 kgraph 完全独立并存）──
    # 工作目录：centroids.npy / 簇文件全部落在这里
    GLOBAL_KGRAPH_WORKSPACE: str = "global_workspace"
    # 聚类簇数 K（数据不足时自适应收缩到 min(K, 样本数//5+1)）
    GLOBAL_KGRAPH_NUM_CLUSTERS: int = 60
    # 流式批次大小（partial_fit 每批向量数，1000~5000 区间）
    GLOBAL_KGRAPH_BATCH_SIZE: int = 2000
    # 增量分流阈值：新文本与最近簇中心余弦 >= 该值归入既有簇，否则开新簇预警
    GLOBAL_KGRAPH_ASSIGN_THRESHOLD: float = 0.85
    # 簇摘要目标字数（600~800）
    GLOBAL_KGRAPH_SUMMARY_CHARS: int = 700
    # Reduce 阶段最多组装的社区报告份数（Token 预算）
    GLOBAL_KGRAPH_MAX_REPORTS: int = 12
    # Neo4j 连接（两套图谱共用）
    NEO4J_URI: str = ""
    NEO4J_USER: str = "neo4j"
    NEO4J_PASSWORD: str = ""
    NEO4J_DATABASE: str = "neo4j"
    # 抽取用的大模型：按模型名匹配「模型中心 → 深度思考」里登记并启用的记录，
    # 留空则用该用途下标记为默认的那条。没有可用记录时 KG 任务记失败（不影响主流程）
    KG_LLM_MODEL: str = ""
    # 单次抽取调用的超时（秒）与失败重试次数（网络抖动兜底）。
    # 默认 300 而不是 120：图谱抽取的输出是一段完整的 JSON，用推理模型时
    # 光思考就要一两百秒（实测 qwen3.8-max 对 1400 字正文单批约 170 秒），
    # 120 秒会让抽取**必然超时失败**。慢模型 / 长文档可以再调大。
    KG_LLM_TIMEOUT: int = 300
    KG_LLM_MAX_RETRIES: int = 2
    # 单次调用的输出上限（token）。**0 表示不传该参数**，保持原有行为：
    # 推理模型的思考 token 也算在里面，压得太低会把 JSON 截断成解析失败，
    # 所以默认不设；只有在需要硬性兜住 Token 账单时才调它。
    KG_LLM_MAX_TOKENS: int = 0
    # 单次调用拼接的正文长度（字符）：相邻分块攒够这么多再发给模型，控制调用次数
    KG_CHARS_PER_CALL: int = 1600
    # 单个文档最多调用多少次抽取（超出部分跳过），兜住 Token 账单
    KG_MAX_CALLS_PER_DOC: int = 30
    # 单个文档抽取结果的数量上限（防幻觉刷屏），超出截断
    KG_MAX_NODES_PER_DOC: int = 500
    KG_MAX_EDGES_PER_DOC: int = 1000

    @model_validator(mode="after")
    def _check_secret_key(self) -> "Settings":
        """启动自检：SECRET_KEY 仍是出厂默认值时，开发态告警、非开发态拒绝启动。

        判定「开发态」用本项目既有的开关（APP_ENV / APP_DEBUG，见上）：APP_DEBUG
        为真，或 APP_ENV 落在 dev / development / local / test 任一档，就只记
        ERROR 日志不阻断 —— 否则本地 / 测试环境会因为没配密钥直接起不来。其余
        情形（生产）必须 fail-fast：默认密钥是公开的，任何人都能伪造 JWT。
        """
        if self.SECRET_KEY != _DEFAULT_SECRET_KEY:
            return self
        env = (self.APP_ENV or "").strip().lower()
        is_dev = self.APP_DEBUG or env in {"dev", "development", "local", "test"}
        message = (
            "SECRET_KEY 仍为出厂默认值，任何人都能伪造 JWT。请在 .env 里设置一个"
            "长随机串（如 `openssl rand -hex 32` 生成）"
        )
        if is_dev:
            log.error("%s（当前为开发态，仅告警不阻断启动）", message)
            return self
        raise ValueError(message)

    @property
    def SQLALCHEMY_DATABASE_URI(self) -> str:
        return (
            f"mysql+pymysql://{self.MYSQL_USER}:{self.MYSQL_PASSWORD}"
            f"@{self.MYSQL_HOST}:{self.MYSQL_PORT}/{self.MYSQL_DB}"
            f"?charset={self.MYSQL_CHARSET}"
        )

    def redis_uri(self, db: int) -> str:
        """拼接指定 db 的 Redis 连接串。"""
        auth = f":{self.REDIS_PASSWORD}@" if self.REDIS_PASSWORD else ""
        return f"redis://{auth}{self.REDIS_HOST}:{self.REDIS_PORT}/{db}"

    @property
    def REDIS_URI(self) -> str:
        return self.redis_uri(self.REDIS_DB)

    @property
    def CELERY_BROKER(self) -> str:
        return self.CELERY_BROKER_URL or self.redis_uri(self.CELERY_BROKER_DB)

    @property
    def CELERY_BACKEND(self) -> str:
        return self.CELERY_RESULT_BACKEND or self.redis_uri(self.CELERY_BACKEND_DB)

    @staticmethod
    def _platform_path(win: str, other: str) -> str:
        """按操作系统二选一的路径配置：Windows 取 win，其余平台（Linux / macOS）取 other。

        统一 strip，返回空串表示「这台机器没配」，回落到什么默认值由调用方决定。
        """
        value = win if sys.platform.startswith("win") else other
        return value.strip()

    @property
    def DOCLING_MODEL_ROOT(self) -> str:
        """docling 模型缓存根目录，空串表示用 HF 默认位置 ~/.cache/huggingface。"""
        return self._platform_path(
            self.DOCLING_MODEL_ROOT_WIN, self.DOCLING_MODEL_ROOT_LINUX
        )

    @property
    def PICTURE_OCR_MODEL_ROOT(self) -> str:
        """RapidOCR 模型目录，绝不回落到 rapidocr 包内默认目录。"""
        platform_dir = self._platform_path(
            self.PICTURE_OCR_MODEL_DIR_WIN, self.PICTURE_OCR_MODEL_DIR_LINUX
        )
        if platform_dir:
            return platform_dir
        docling_root = self.DOCLING_MODEL_ROOT
        return str(Path(docling_root) / "rapidocr") if docling_root else ""

    @property
    def FUNASR_MODEL_ROOT(self) -> str:
        """FunASR 模型缓存根目录，落盘在 <root>/models/<仓库名>/snapshots/master。

        空串表示不单独指定，用 ModelScope 默认位置 ~/.cache/modelscope。
        只在 FUNASR_HUB=ms 时生效：hub=hf 时 FunASR 走 huggingface_hub，
        落点由 HF_HOME 决定，只能跟 docling 共用一份 HF 缓存。
        """
        return self._platform_path(
            self.FUNASR_MODEL_ROOT_WIN, self.FUNASR_MODEL_ROOT_LINUX
        )

    @property
    def CORS_ORIGINS_LIST(self) -> List[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def PLUGIN_INDEX_FILE(self) -> str:
        if self.PLUGIN_INDEX_PATH:
            return self.PLUGIN_INDEX_PATH
        return str(
            Path(__file__).resolve().parents[2] / "deploy" / "plugin-index" / "index.json"
        )

    # ── 技能包（Skill Packs）────────────────────────────────────────────
    # 技能包本体存对象存储（复用上面的 STORAGE_* 配置，生产为 MinIO）；这里只管
    # 策略与限额。脚本执行分两层（见 docs/skill-pack-design.md 第 11 节）：
    #   ① 全局总闸 = 本节的 SKILL_SCRIPT_ENABLED（部署级，像 code 节点的开关）；
    #   ② 技能包级开关 = skill_packs.scripts_enabled（数据库字段 + 页面开关，默认关）。

    #: 全局总闸：高安全部署可整体关掉「执行技能包里的脚本」。
    SKILL_SCRIPT_ENABLED: bool = True
    #: 单个技能包压缩包大小上限（字节），默认 50MB。
    SKILL_PACK_MAX_BYTES: int = 50 * 1024 * 1024
    #: 包内单个文件大小上限（字节），默认 10MB。
    SKILL_PACK_MAX_FILE_BYTES: int = 10 * 1024 * 1024
    #: git 克隆超时（秒）。
    SKILL_GIT_TIMEOUT_SECONDS: int = 60
    #: skills.sh 市场基址；搜索走 `GET {base}/api/search?q=`。
    SKILL_MARKET_BASE_URL: str = "https://skills.sh"
    #: 市场/网络请求超时（秒）。
    SKILL_MARKET_TIMEOUT_SECONDS: int = 20
    #: SkillHub（skillhub.cn）市场基址。skillhub.cn 是纯前端站，数据都在这个 API 域名上：
    #: 搜索走 `GET {base}/api/skills`，整包下载走 `GET {base}/api/v1/download`（302 到 COS zip）。
    #: 留空表示关闭该来源。
    SKILLHUB_BASE_URL: str = "https://api.skillhub.cn"
    #: SkillHub 请求超时（秒）。比 skills.sh 宽松些：整包下载最大实测几百 KB，但冷启动偶发变慢。
    SKILLHUB_TIMEOUT_SECONDS: int = 30
    #: 「从示例 / 录音反推技能包」用的大模型 id（模型中心的深度思考模型）；
    #: 留 0 表示用模型中心的默认记录。
    SKILL_DRAFT_MODEL_ID: int = 0

    # ── 插件市场（DSH bundle）────────────────────────────────────────────
    # 插件是 npm/git 包，安装会改任务引擎的 profile；因此只允许管理员操作，
    # 目录只来自自建审核索引（format 1 JSON），不开放用户自定义索引源。
    #: 总开关；关闭后接口只返回空目录。
    PLUGIN_MARKET_ENABLED: bool = True
    #: 审核索引文件路径；留空 = <仓库>/deploy/plugin-index/index.json。
    PLUGIN_INDEX_PATH: str = ""
    #: 索引文件缓存秒数（按 mtime 自动失效，这里只是最小刷新间隔）。
    PLUGIN_INDEX_REFRESH_S: int = 60
    #: 单次安装/卸载任务在引擎侧的超时（秒）。
    PLUGIN_JOB_TIMEOUT_S: int = 1800
    #: 查询引擎安装进度的轮询间隔（秒）。
    PLUGIN_JOB_POLL_S: float = 1.0

    # ── AI 安全策略（P1）────────────────────────────────────────────────
    #: 总开关；关闭后不下发运行策略，引擎只按自己的平台基线执行。
    SECURITY_ENFORCE: bool = True
    #: 平台基线（JSON）；租户只能在此基础上收紧。
    SECURITY_BASELINE_JSON: str = "{}"

    #: 内部路径标记（逗号分隔）：任务对外输出时，命中这些标记的绝对路径会被
    #: 替换成「工作区/文件名」，避免把服务器部署目录暴露给前端。
    #: 留空使用 `app/core/path_redaction.py` 里的内置默认值；换部署目录时可在此追加。
    INTERNAL_PATH_MARKERS: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
