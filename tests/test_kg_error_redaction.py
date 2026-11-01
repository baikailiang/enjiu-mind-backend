"""图谱错误的用户侧脱敏，以及 Neo4j 失效连接的一次性重试。"""
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.schemas.graph import TaskGraphResponse
from app.schemas.import_task import ImportTask
from app.services.knowledge_graph.ingestion import friendly_graph_error
from app.services.knowledge_graph.store import GraphError, Neo4jGraph

RAW_GRAPH_ERROR = (
    "GraphError: Cypher 执行失败：Failed to read from defunct connection "
    "IPv4Address(('106.75.245.188', 7687)) "
    "(ResolvedIPv4Address(('106.75.245.188', 7687)))"
)


def _task_payload(result):
    now = datetime.now()
    return {
        "id": 1,
        "task_id": "task-kg",
        "batch_id": "batch-kg",
        "kb_id": 2,
        "filename": "课程大纲.pptx",
        "file_size": 1024,
        "status": "success",
        "current_stage": "success",
        "progress": 100,
        "stage_message": "导入完成",
        "error_message": None,
        "attempt_count": 1,
        "markdown_path": None,
        "image_paths": [],
        "result": result,
        "url_source_id": None,
        "source_url": None,
        "canonical_url": None,
        "parent_task_id": None,
        "task_type": "document",
        "started_at": now,
        "finished_at": now,
        "created_at": now,
        "updated_at": now,
    }


def test_import_task_result_hides_graph_internal_error_from_user():
    task = ImportTask.model_validate(
        _task_payload(
            {
                "kg": {"status": "failed", "error": RAW_GRAPH_ERROR,
                       "errors": [RAW_GRAPH_ERROR]},
                "kg_global": {"status": "failed", "error": RAW_GRAPH_ERROR,
                              "errors": [RAW_GRAPH_ERROR]},
            }
        )
    )

    kg = task.result["kg"]
    kg_global = task.result["kg_global"]
    assert "106.75.245.188" not in str(kg)
    assert "Cypher" not in str(kg)
    assert "GraphError" not in str(kg)
    assert "图数据库暂时不可用" in kg["error"]
    assert "图数据库暂时不可用" in kg["errors"][0]
    assert "106.75.245.188" not in str(kg_global)


def test_import_task_result_keeps_non_internal_kg_error():
    task = ImportTask.model_validate(
        _task_payload({"kg": {"status": "failed", "error": "大模型未配置"}})
    )
    assert task.result["kg"]["error"] == "大模型未配置"


def test_task_graph_response_hides_graph_internal_error():
    response = TaskGraphResponse(
        task_id="task-kg",
        kb_id=2,
        filename="课程大纲.pptx",
        nodes=[],
        edges=[],
        kg={"status": "failed", "error": RAW_GRAPH_ERROR, "errors": [RAW_GRAPH_ERROR]},
    )
    assert "106.75.245.188" not in str(response.kg)
    assert "Cypher" not in str(response.kg)
    assert "图数据库暂时不可用" in response.kg["error"]


def test_friendly_graph_error_does_not_include_endpoint_or_cypher():
    message = friendly_graph_error(RuntimeError(RAW_GRAPH_ERROR))
    assert "106.75.245.188" not in message
    assert "Cypher" not in message
    assert "图数据库暂时不可用" in message


class _Result:
    def data(self):
        return [{"ok": 1}]


class _RetrySession:
    def __init__(self, driver):
        self.driver = driver

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def run(self, cypher, **params):
        self.driver.calls += 1
        if self.driver.calls == 1:
            raise RuntimeError(
                "Failed to read from defunct connection "
                "IPv4Address(('106.75.245.188', 7687))"
            )
        return _Result()


class _RetryDriver:
    def __init__(self):
        self.calls = 0

    def session(self, **kwargs):
        return _RetrySession(self)


def test_neo4j_run_retries_once_after_defunct_connection():
    graph = object.__new__(Neo4jGraph)
    graph.database = "neo4j"
    graph._driver = _RetryDriver()

    assert graph.run("RETURN 1 AS ok") == [{"ok": 1}]
    assert graph._driver.calls == 2


class _FailingSession:
    def __init__(self, driver):
        self.driver = driver

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def run(self, cypher, **params):
        self.driver.calls += 1
        raise RuntimeError("CypherSyntaxError: invalid syntax")


class _FailingDriver:
    def __init__(self):
        self.calls = 0

    def session(self, **kwargs):
        return _FailingSession(self)


def test_neo4j_run_does_not_retry_non_connection_errors():
    graph = object.__new__(Neo4jGraph)
    graph.database = "neo4j"
    graph._driver = _FailingDriver()

    with pytest.raises(GraphError):
        graph.run("BAD CYPHER")
    assert graph._driver.calls == 1
