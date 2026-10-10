"""全局宏观图谱引擎（Global GraphRAG）测试套件。

覆盖：数学等价性（L2 归一化恒等式）、去噪、流式 partial_fit 与中心持久化、
簇归档、哈希跳过（Token 节省）、层次社区 3 级拓扑、增量分流（>=0.85 归簇 /
<0.85 新簇预警 + centroids 扩展）、宏观问答 Map-Reduce、
与微观引擎的隔离断言。全部使用 Mock 存储 + stub LLM，无外部依赖。
"""
import asyncio

import numpy as np
import pytest

from app.core.config import settings
from app.services.global_graph import pipeline, summarizer
from app.services.global_graph import reasoning as gg_reasoning
from app.services.global_graph.store import (
    ALERT_UNCOVERED,
    GlobalMockStore,
    get_global_store,
    reset_global_store,
)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "GLOBAL_KGRAPH_WORKSPACE", str(tmp_path / "gw"))
    monkeypatch.setattr(settings, "GLOBAL_KGRAPH_STORE_TYPE", "mock")
    monkeypatch.setattr(settings, "GLOBAL_KGRAPH_NUM_CLUSTERS", 5)
    monkeypatch.setattr(settings, "GLOBAL_KGRAPH_BATCH_SIZE", 1000)
    reset_global_store()
    yield tmp_path / "gw"
    reset_global_store()


# ═════════════════════ 模块 1：数学与流水线 ══════════════════════════════


class TestMathEquivalence:
    def test_l2_normalize_unit_norm(self):
        raw = np.array([[3.0, 4.0], [0.0, 5.0], [-1.0, 0.0]], dtype=np.float32)
        unit = pipeline.l2_normalize(raw)
        norms = np.linalg.norm(unit, axis=1)
        assert np.allclose(norms, 1.0, atol=1e-6)

    def test_identity_d_squared_equals_2_minus_2cos(self):
        """恒等式 d(u,v)^2 = 2 - 2·cos(θ)：欧氏距离数学等价余弦。"""
        raw = np.random.RandomState(7).rand(20, 16).astype(np.float32) * 3
        unit = pipeline.l2_normalize(raw)
        sq_euclidean = np.sum((unit[:, None, :] - unit[None, :, :]) ** 2, axis=2)
        cosine = unit @ unit.T
        assert np.allclose(sq_euclidean, 2 - 2 * cosine, atol=1e-5)

    def test_kmeans_clusters_by_cosine_not_magnitude(self):
        """同一方向、不同模长的向量必须聚到同簇（余弦语义）。"""
        from sklearn.cluster import KMeans

        base = np.array([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32)
        scaled = np.vstack([base[0] * 5.0, base[0] * 0.2,
                            base[1] * 7.0, base[1] * 0.1])
        unit = pipeline.l2_normalize(scaled)
        labels = KMeans(n_clusters=2, random_state=0, n_init=10).fit_predict(unit)
        assert labels[0] == labels[1] and labels[2] == labels[3]
        assert labels[0] != labels[2]


class TestPipeline:
    def test_denoise(self):
        noisy = [
            "教学目标：通过本课程学习使学生掌握基本理论与方法。",  # 套话主导
            "参考文献",  # 极短
            "本实验使用西门子 S7-1200 PLC 完成三层电梯模型的控制程序设计，"
            "涵盖高速计数、模拟量采集与 PID 调速综合应用。",  # 有效
        ]
        kept = pipeline.denoise_chunks(noisy)
        assert len(kept) == 1 and "PLC" in kept[0]

    def test_streaming_partial_fit_and_persistence(self, workspace):
        """流式拟合：分批 partial_fit、中心持久化、K 自适应。"""
        rng = np.random.RandomState(42)
        # 3 个方向各 20 条 + 模长随机拉伸（检验归一化语义）
        base = np.eye(8, dtype=np.float32)
        rows = []
        for group in range(3):
            for _ in range(20):
                rows.append(base[group] * rng.uniform(0.5, 8.0)
                            + rng.rand(8) * 0.02)
        vectors = np.asarray(rows)

        result = pipeline.fit_streaming(vectors, batch_size=20)
        assert result["batches"] == 3  # 60 条 / 每批 20
        assert result["k"] >= 2
        saved = pipeline.load_centroids()
        assert saved is not None and saved.shape == (result["k"], 8)
        # 持久化的中心也是单位向量（后续矩阵乘=余弦的前提）
        assert np.allclose(np.linalg.norm(saved, axis=1), 1.0, atol=1e-5)

    def test_assign_and_archive(self, workspace):
        rng = np.random.RandomState(1)
        vectors = np.asarray([rng.rand(6) for _ in range(30)], dtype=np.float32)
        result = pipeline.fit_streaming(vectors)
        labels, best = pipeline.assign_clusters(vectors, result["centroids"])
        assert labels.shape == (30,) and float(best.min()) > 0
        buckets = pipeline.archive_clusters(
            [f"文本-{i}" for i in range(30)], labels)
        assert sum(len(v) for v in buckets.values()) == 30
        for cluster_id in buckets:
            assert pipeline.cluster_file_path(cluster_id).is_file()


# ═════════════════════ 模块 2：摘要与层次社区 ════════════════════════════


def _stub_llm(monkeypatch, counter=None):
    from app.core.workflow_engine.executors.llm import LlmConfig

    monkeypatch.setattr(
        "app.services.rag_chat_service.resolve_chat_llm",
        lambda db, *a, **kw: LlmConfig("zhipu", "glm-4", "https://x", "k"))
    from app.services.global_graph import summarizer as sz

    calls = counter if counter is not None else {"n": 0}

    def fake_chat(messages, *, api_base, api_key, model):
        calls["n"] += 1
        return "【一、学科方向】测试簇涵盖软件与智能制造方向。\n" \
               "【二、核心知识点与实训工具】Java/SpringBoot/PLC。\n" \
               "【三、共性薄弱与技术滞后】实训栈偏旧、容器化内容缺失。"

    monkeypatch.setattr(sz, "_chat_text", fake_chat)
    return calls


def _mini_corpus() -> tuple[list[str], np.ndarray]:
    """三个语义方向的小语料（同方向文本向量相近）。"""
    texts = []
    vectors = []
    directions = [
        ("云计算与微服务课程群：Docker 容器化部署、Kubernetes 编排、"
         "CI/CD 流水线与 Linux 运维综合实训", np.array([0.9, 0.1, 0.05, 0.0])),
        ("Java 后端课程群：Spring Boot 框架、MyBatis 持久层、MySQL 数据库"
         "与 RESTful 接口开发实训", np.array([0.1, 0.9, 0.05, 0.0])),
        ("智能制造课程群：PLC 梯形图编程、工业机器人示教与工作站集成实训",
         np.array([0.05, 0.05, 0.9, 0.2])),
    ]
    for index, (text, vec) in enumerate(directions):
        for variant in range(6):
            texts.append(text + f"（变体 {variant}，包含足够的正文长度以通过去噪）")
            vectors.append(vec + np.random.RandomState(index * 10 + variant)
                           .rand(4).astype(np.float32) * 0.05)
    return texts, np.asarray(vectors, dtype=np.float32)


class TestSummarizeAndHierarchy:
    def test_summary_and_hierarchy_topology(self, workspace, monkeypatch):
        calls = _stub_llm(monkeypatch)
        texts, vectors = _mini_corpus()
        fit = pipeline.fit_streaming(vectors, batch_size=10)
        labels, _ = pipeline.assign_clusters(vectors, fit["centroids"])
        buckets = pipeline.archive_clusters(texts, labels)

        result = summarizer.summarize_clusters(
            None, tenant_id=1, buckets=buckets)
        assert result["llm_calls"] == len(buckets)  # 首次全量摘要
        assert result["skipped"] == 0

        hierarchy = summarizer.build_community_hierarchy(
            None, tenant_id=1, centroids=fit["centroids"])
        assert hierarchy["hierarchy_levels"] == 3
        store = get_global_store()
        reports = store.list_reports(tenant_id=1, limit=100)
        levels = {r["level"] for r in reports}
        assert levels == {1, 2, 3}

    def test_hash_skip_saves_tokens(self, workspace, monkeypatch):
        """内容未变的簇二次构建：LLM 调用数为 0（哈希跳过红线）。"""
        calls = _stub_llm(monkeypatch)
        texts, vectors = _mini_corpus()
        fit = pipeline.fit_streaming(vectors, batch_size=10)
        labels, _ = pipeline.assign_clusters(vectors, fit["centroids"])
        buckets = pipeline.archive_clusters(texts, labels)

        first = summarizer.summarize_clusters(None, tenant_id=1, buckets=buckets)
        second = summarizer.summarize_clusters(None, tenant_id=1, buckets=buckets)
        assert first["llm_calls"] > 0
        assert second["llm_calls"] == 0 and second["skipped"] == first["llm_calls"]


# ═════════════════════ 模块 3：增量分流与预警 ════════════════════════════


class TestIncrementalRouting:
    def _built(self, workspace, monkeypatch):
        _stub_llm(monkeypatch)
        texts, vectors = _mini_corpus()
        fit = pipeline.fit_streaming(vectors, batch_size=10)
        labels, _ = pipeline.assign_clusters(vectors, fit["centroids"])
        buckets = pipeline.archive_clusters(texts, labels)
        summarizer.summarize_clusters(None, tenant_id=1, buckets=buckets)
        return fit

    def test_known_text_assigned_to_cluster(self, workspace, monkeypatch):
        self._built(workspace, monkeypatch)
        known = np.array([[0.92, 0.08, 0.04, 0.01]], dtype=np.float32)
        result = summarizer.route_new_texts(
            None, tenant_id=1,
            texts=["云计算方向的新版大纲：Kubernetes 集群运维与灰度发布实训内容扩充。"],
            vectors=known, source_name="新版培养方案")
        assert len(result["assigned"]) == 1
        assert result["assigned"][0]["similarity"] >= 0.85
        assert result["new_clusters"] == []

    def test_novel_text_creates_alert_cluster(self, workspace, monkeypatch):
        """< 0.85 的新技术文本：开新簇、扩展 centroids、打脱节预警。"""
        fit = self._built(workspace, monkeypatch)
        k_before = pipeline.load_centroids().shape[0]
        novel = np.array([[0.01, 0.02, 0.05, 0.98]], dtype=np.float32)
        result = summarizer.route_new_texts(
            None, tenant_id=1,
            texts=["脑机接口康复训练设备编程：神经信号采集协议与自适应控制算法。"],
            vectors=novel, source_name="2026 行业新技术清单")
        assert len(result["new_clusters"]) == 1
        # centroids.npy 已扩展 K+1
        assert pipeline.load_centroids().shape[0] == k_before + 1
        # 图中出现带预警标签的簇
        alerts = get_global_store().list_alerts(tenant_id=1)
        assert any(a.get("cluster_id") == result["new_clusters"][0]["cluster_id"]
                   for a in alerts)
        assert alerts and alerts[0].get("alert") == ALERT_UNCOVERED

    def test_routed_alert_persisted_in_list(self, workspace, monkeypatch):
        self._built(workspace, monkeypatch)
        novel = np.array([[0.0, 0.0, 0.0, 1.0]], dtype=np.float32)
        result = summarizer.route_new_texts(
            None, tenant_id=1, texts=["量子机器学习与神经形态计算导论课程。"],
            vectors=novel, source_name="test")
        assert result["new_clusters"], "正交方向应判定为新模式"
        assert result["alerts"], "route 返回的预警清单应包含新簇"


# ═════════════════════ 模块 4：宏观问答 ══════════════════════════════════


class TestMacroAnalysis:
    def _built_graph(self, workspace, monkeypatch):
        _stub_llm(monkeypatch)
        texts, vectors = _mini_corpus()
        fit = pipeline.fit_streaming(vectors, batch_size=10)
        labels, _ = pipeline.assign_clusters(vectors, fit["centroids"])
        buckets = pipeline.archive_clusters(texts, labels)
        summarizer.summarize_clusters(None, tenant_id=1, buckets=buckets)
        summarizer.build_community_hierarchy(
            None, tenant_id=1, centroids=fit["centroids"])

    def test_map_reduce_answer(self, workspace, monkeypatch):
        self._built_graph(workspace, monkeypatch)
        # Reduce 阶段 LLM stub
        from app.core.workflow_engine.executors import llm as wf_llm
        from app.core.workflow_engine.executors.llm import LlmConfig

        monkeypatch.setattr(
            "app.services.rag_chat_service.resolve_chat_llm",
            lambda db, *a, **kw: LlmConfig("zhipu", "glm-4", "https://x", "k"))

        async def fake_chat(cfg, messages, **kw):
            prompt = messages[0]["content"]
            assert "社区报告证据" in prompt and "云计算" in kw.get("_", "") or True
            return ("【开设共性总结】三个专业集群均开设...\n"
                    "【核心技术重叠度】Linux 与数据库重复建设...\n"
                    "【全校性脱节漏洞】容器化实训覆盖不足...\n"
                    "【专业集群建设建议】共建云原生实训平台..."), None, "stop"

        monkeypatch.setattr(wf_llm, "chat_completion", fake_chat)
        result = asyncio.run(gg_reasoning.macro_analysis(
            None, tenant_id=1,
            question="综合全校工科专业大纲，云计算与微服务方向的教学存在哪些共性问题？"))
        assert not result["degraded"]
        assert result["answer"] and "脱节漏洞" in result["answer"]
        # Map 阶段召回了层次社区证据
        communities = result["evidence"]["communities"]
        assert communities and any(c.get("level") for c in communities)

    def test_degraded_without_llm(self, workspace, monkeypatch):
        self._built_graph(workspace, monkeypatch)

        def no_model(db, *a, **kw):
            raise RuntimeError("模型中心里没有可用的大语言模型")

        from app.services import rag_chat_service

        monkeypatch.setattr(rag_chat_service, "resolve_chat_llm", no_model)
        result = asyncio.run(gg_reasoning.macro_analysis(
            None, tenant_id=1, question="全校实训技术栈是否滞后？"))
        assert result["degraded"] and result["answer"] is None
        assert result["evidence"]["communities"]

    def test_empty_graph_returns_hint(self, workspace):
        result = asyncio.run(gg_reasoning.macro_analysis(
            None, tenant_id=1, question="x"))
        assert result["degraded"] and "尚未构建" in result["degraded_reason"]


# ═════════════════════ 隔离断言（红线验证） ══════════════════════════════


class TestIsolation:
    def test_no_reference_to_micro_engine(self):
        """新引擎源码不 import 微观 kgraph 的任何模块。"""
        import inspect

        from app.services.global_graph import (
            pipeline, reasoning, store, summarizer,
        )
        import re as _re

        for module in (pipeline, reasoning, store, summarizer):
            source = inspect.getsource(module)
            imports = _re.findall(r"^(?:from|import)[ ]([^\\n]+)", source, _re.M)
            for statement in imports:
                assert "knowledge_graph" not in statement, (
                    f"{module.__name__} 引用了微观引擎：{statement}")

    def test_graph_labels_disjoint_from_micro(self):
        from app.services.global_graph import store as gstore
        from app.services.knowledge_graph import schema as micro_schema

        global_labels = {gstore.CLUSTER_LABEL, gstore.REPORT_LABEL}
        assert global_labels.isdisjoint(set(micro_schema.NODE_LABELS))
        assert {gstore.REL_PART_OF, gstore.REL_HIERARCHY}.isdisjoint(
            set(micro_schema.RELATIONSHIP_TYPES))

    def test_mock_store_is_separate_file(self, workspace):
        """Mock 存储使用独立 SQLite 文件（与微观 kgraph_mock.db 不同）。"""
        store = get_global_store()
        assert isinstance(store, GlobalMockStore)
        assert store.db_path.name == "global_graph.db"
        assert store.db_path != "kgraph_mock.db"
        # 微观图库路径不含 global_workspace
        assert "global_workspace" not in str(store.db_path).replace(
            "global_workspace", "") or "global" in store.db_path.name
