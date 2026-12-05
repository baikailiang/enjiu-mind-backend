"""
Celery 应用实例。

worker 启动方式见 README；任务定义在 app/tasks/ 下，通过 include 显式注册。
"""
from celery import Celery
from kombu import Exchange, Queue

from app.core.config import settings

celery_app = Celery(
    "enjiu_mind",
    broker=settings.CELERY_BROKER,
    backend=settings.CELERY_BACKEND,
    include=[
        "app.tasks.import_tasks",
        "app.tasks.desktop_media_tasks",
        "app.tasks.workflow_input_tasks",
        "app.tasks.topic_tasks",
    ],
)

celery_app.conf.beat_schedule = {
    "cleanup-expired-desktop-media": {"task": "desktop_media.cleanup", "schedule": 1800.0},
    "sync-due-url-sources": {
        "task": "import_tasks.sync_due_url_sources",
        "schedule": 60.0,
    },
    "cleanup-expired-workflow-inputs": {
        "task": "workflow_inputs.cleanup_expired",
        "schedule": 1800.0,
    },
}

celery_app.conf.update(
    # 序列化：只收 json，避免 pickle 带来的反序列化风险
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="Asia/Shanghai",
    enable_utc=False,
    # ── 关键：worker 意外死亡时消息不丢 ────────────────────────────────────────
    # acks_late：任务执行完才 ack，worker 被 kill 时消息仍在队列里
    task_acks_late=True,
    # worker 丢失（进程被杀 / OOM）时把消息重新入队，而不是直接丢弃
    task_reject_on_worker_lost=True,
    # Redis 没有原生 ack，靠 visibility_timeout 决定多久没 ack 就重投。
    # 必须大于任务硬超时，否则长任务会被重复投递
    broker_transport_options={
        "visibility_timeout": settings.CELERY_VISIBILITY_TIMEOUT,
    },
    broker_connection_retry_on_startup=True,
    # ── 长耗时 CPU 任务的调优 ─────────────────────────────────────────────────
    # 解析任务耗时长且不均匀，一次只预取一条，避免任务堆在某个 worker 上排队
    worker_prefetch_multiplier=1,
    task_time_limit=settings.CELERY_TASK_TIME_LIMIT,
    task_soft_time_limit=settings.CELERY_TASK_SOFT_TIME_LIMIT,
    # docling 常驻内存较大，跑若干任务后回收子进程，防止内存只涨不降
    worker_max_tasks_per_child=8,
    # 任务进展与结果都记录在 MySQL 的 knowledge_import_tasks 表里，
    # 不依赖 result backend，这里忽略结果写入以减少 Redis 压力
    task_ignore_result=True,
    result_expires=3600,
    # ── 队列拆分：导入与维护互不阻塞 ───────────────────────────────────────
    # 文档解析/向量化/图谱是长任务；URL 定时同步、清理、工作流资产过期是短维护
    # 任务。共用一条队列时，两个长导入就能让维护任务饿死。这里按任务名分流，
    # 部署时分别启动 imports / maintenance 两个 worker。
    task_default_queue=settings.CELERY_MAINTENANCE_QUEUE,
    task_create_missing_queues=True,
    # 显式声明两条队列。worker 不带 -Q 启动时（本地开发最常见）会消费这里声明的
    # 全部队列；否则默认只消费 task_default_queue，导入任务会一直停在 imports 里。
    # 生产仍由 entrypoint 用 -Q 分别启动 imports / maintenance 两个 worker。
    task_queues=(
        Queue(
            settings.CELERY_IMPORT_QUEUE,
            Exchange(settings.CELERY_IMPORT_QUEUE, type="direct"),
            routing_key=settings.CELERY_IMPORT_QUEUE,
        ),
        Queue(
            settings.CELERY_MAINTENANCE_QUEUE,
            Exchange(settings.CELERY_MAINTENANCE_QUEUE, type="direct"),
            routing_key=settings.CELERY_MAINTENANCE_QUEUE,
        ),
    ),
    task_routes={
        "desktop_media.process": {"queue": settings.CELERY_IMPORT_QUEUE},
        "import_tasks.run_import_task": {"queue": settings.CELERY_IMPORT_QUEUE},
        "import_tasks.run_reindex_task": {"queue": settings.CELERY_IMPORT_QUEUE},
        "import_tasks.run_url_source": {"queue": settings.CELERY_IMPORT_QUEUE},
        "import_tasks.sync_due_url_sources": {
            "queue": settings.CELERY_MAINTENANCE_QUEUE
        },
        "import_tasks.cleanup_deleted_task": {
            "queue": settings.CELERY_MAINTENANCE_QUEUE
        },
        # 文档地图是导入后的轻量后置任务：放维护队列，避免拖住下一次文档解析
        "import_tasks.build_document_map": {
            "queue": settings.CELERY_MAINTENANCE_QUEUE
        },
        # 专题整理是批次后的后台聚类：同样不占导入队列
        "topic_tasks.organize_topics": {
            "queue": settings.CELERY_MAINTENANCE_QUEUE
        },
        "workflow_inputs.cleanup_expired": {
            "queue": settings.CELERY_MAINTENANCE_QUEUE
        },
    },
)
