"""导入任务必须落在 imports 队列，且默认 worker 要能消费它。

背景：本地启动 worker 漏掉 `-Q imports,maintenance` 时，Celery 只消费
`task_default_queue`（maintenance），导入任务会一直停在 imports 里显示「排队中」。
celery_app 显式声明两条队列后，不带 -Q 启动也会一起消费。
"""
from app.core.celery_app import celery_app
from app.core.config import settings


def test_default_worker_declares_import_and_maintenance_queues():
    assert set(celery_app.amqp.queues) >= {
        settings.CELERY_IMPORT_QUEUE,
        settings.CELERY_MAINTENANCE_QUEUE,
    }


def test_import_tasks_route_to_import_queue():
    routes = celery_app.conf.task_routes
    for task_name in (
        "import_tasks.run_import_task",
        "import_tasks.run_reindex_task",
        "import_tasks.run_url_source",
    ):
        assert routes[task_name]["queue"] == settings.CELERY_IMPORT_QUEUE
