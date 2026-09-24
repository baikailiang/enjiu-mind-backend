"""导入任务删除：记录同步删、产物异步清。

删除接口曾经把「删记录 + 删文件 + 删 Milvus 向量 + 删图谱」全做在一个请求里，
Milvus / Neo4j / 对象存储都是网络调用，于是点一次删除要卡好几秒。
现在拆成两步：请求里只删行（快），清理投给 Celery 后台。

这里验证拆分后的契约，重点在**删行之前必须把清理信息抓下来** ——
行删掉之后就回查不到了，这是最容易写错的地方。
"""
from types import SimpleNamespace

from app.services import import_task_service
from app.services.import_task_service import TaskCleanupPayload


# ═══════════════════════════ payload 序列化 ════════════════════════════════


def test_payload_round_trips_through_dict():
    """payload 要经 Celery 序列化，必须能无损往返。"""
    original = TaskCleanupPayload(
        task_id="t1",
        storage_key="tenants/1/knowledge_bases/2/documents/t1_a.pdf",
        source_path="D:/uploads/tenants/1/knowledge_bases/2/documents/t1_a.pdf",
        output_dir="parsed/kb_2/t1",
    )
    restored = TaskCleanupPayload.from_dict(original.to_dict())
    assert restored == original


def test_payload_dict_is_json_safe():
    """值必须是 JSON 原生类型，否则 Celery 投递时会炸。"""
    import json

    data = TaskCleanupPayload(task_id="t1", storage_key=None,
                              source_path="p", output_dir="o").to_dict()
    assert json.loads(json.dumps(data)) == data


def test_payload_from_dict_tolerates_missing_keys():
    """旧版本投递过来的消息可能缺字段，不能因此抛异常。"""
    restored = TaskCleanupPayload.from_dict({})
    assert restored.task_id == "" and restored.storage_key is None


# ═══════════════════════════ 删行与抓取 ════════════════════════════════════


class _FakeSession:
    def __init__(self):
        self.deleted = []
        self.committed = 0

    def delete(self, row):
        self.deleted.append(row)

    def commit(self):
        self.committed += 1


def _task(**over):
    base = dict(
        task_id="t1",
        storage_key="tenants/1/knowledge_bases/2/documents/t1_a.pdf",
        source_path="D:/uploads/t1_a.pdf",
        output_dir="parsed/kb_2/t1",
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_delete_task_record_returns_payload_captured_before_delete():
    """删行之前抓信息 —— 删完之后 task 对象就用不了了。"""
    db = _FakeSession()
    task = _task()

    payload = import_task_service.delete_task_record(db, task)

    assert db.deleted == [task]          # 行确实被删了
    assert db.committed == 1             # 且已提交（列表要立刻少一条）
    assert payload.task_id == "t1"
    assert payload.storage_key == task.storage_key
    assert payload.source_path == task.source_path
    assert payload.output_dir == task.output_dir


def test_delete_task_record_does_not_touch_files_or_vectors(monkeypatch):
    """同步路径绝不能碰网络 —— 碰了就等于没做异步化。"""
    called = []
    monkeypatch.setattr(import_task_service, "_remove_task_files",
                        lambda *a, **kw: called.append("files"))
    monkeypatch.setattr(import_task_service, "cleanup_task_artifacts",
                        lambda *a, **kw: called.append("artifacts"))

    db = _FakeSession()
    import_task_service.delete_task_record(db, _task())

    assert called == [], f"同步删行路径不应做清理，实际做了：{called}"


# ═══════════════════════════ 后台清理 ══════════════════════════════════════


def test_cleanup_uses_payload_attributes(monkeypatch):
    """清理只依赖 payload，不需要任务行还在。"""
    removed = []
    monkeypatch.setattr(import_task_service, "_remove_task_files",
                        lambda shim: removed.append(shim))

    payload = TaskCleanupPayload(task_id="t1", storage_key="k",
                                 source_path="s", output_dir="o")
    import_task_service.cleanup_task_artifacts(payload)

    assert len(removed) == 1
    shim = removed[0]
    # 喂给文件清理逻辑的是个只带三个属性的轻量对象
    assert shim.storage_key == "k" and shim.source_path == "s"
    assert shim.output_dir == "o"


def test_cleanup_tolerates_missing_paths(monkeypatch):
    """老数据可能没有 storage_key / 路径，清理不能因此抛异常。"""
    monkeypatch.setattr(import_task_service, "_remove_task_files",
                        lambda shim: None)
    import_task_service.cleanup_task_artifacts(TaskCleanupPayload(task_id="t1"))


def test_cleanup_swallows_vector_and_graph_failures(monkeypatch):
    """清理跑在后台，没有请求方能收到异常 —— 失败必须吞掉只记日志。"""
    monkeypatch.setattr(import_task_service, "_remove_task_files",
                        lambda shim: None)
    monkeypatch.setattr(import_task_service.settings, "MILVUS_URI", "http://milvus:19530")

    def boom(*a, **kw):
        raise RuntimeError("Milvus 挂了")

    monkeypatch.setattr(import_task_service.milvus_client, "delete_by_task", boom)

    # 不抛异常即为通过
    import_task_service.cleanup_task_artifacts(TaskCleanupPayload(task_id="t1"))


# ═══════════════════════════ Celery 任务 ═══════════════════════════════════


def test_cleanup_task_skips_empty_payload(monkeypatch):
    from app.tasks import import_tasks

    called = []
    monkeypatch.setattr(import_task_service, "cleanup_task_artifacts",
                        lambda p: called.append(p))

    result = import_tasks.cleanup_deleted_task.run({"task_id": ""})
    assert result == "" and called == []


def test_cleanup_task_delegates_to_service(monkeypatch):
    from app.tasks import import_tasks

    seen = []
    monkeypatch.setattr(import_task_service, "cleanup_task_artifacts",
                        lambda p: seen.append(p))

    payload = TaskCleanupPayload(task_id="t9", storage_key="k").to_dict()
    result = import_tasks.cleanup_deleted_task.run(payload)

    assert result == "t9"
    assert len(seen) == 1 and seen[0].task_id == "t9"
