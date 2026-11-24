"""动态课程与实训构建/更新流水线（Ingestion Pipeline，模块 4）。

两段式：
1. `extract_course_structure`：LLM 从文档正文抽取动态层实体
   （CourseInstance / KnowledgePoint / PracticumProject / ToolTechnology 与
   四类动态关系，严格按 Schema 白名单）；
2. `ingest_extraction`：写入图库。**写锁安全规范**——静态本体
   （IndustryStandard / JobRole / RequiredSkill / IndustrySkillConcept）
   在 Cypher 中只出现于 MATCH 子句，MERGE 仅作用于动态层节点与关系，
   杜绝高并发下的死锁；向量对齐（RESOLVED_TO）由桥梁层判定后仅对
   已 MATCH 到的标准概念建关系。

幂等：所有写入带 provenance（props.task_id）；同一任务重跑先清掉自己的
旧关系与孤立节点，全局已对齐的其他关系不受影响。

入口 `build_for_task`：导入流水线的可选后置任务（enable_kg 触发），任何
异常都被 `import_task_service` 的兜底网接住，绝不打断解析与向量化主流程。
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import httpx

from app.core.config import settings
from app.services.knowledge_graph.ontology import (
    AlignmentResult,
    resolve_texts,
)
from app.services.knowledge_graph.schema import (
    LABEL_COURSE_INSTANCE,
    LABEL_KNOWLEDGE_POINT,
    LABEL_PRACTICUM_PROJECT,
    LABEL_PROGRAM_MAJOR,
    LABEL_TOOL_TECHNOLOGY,
    REL_CONTAINS,
    REL_HAS_COURSE,
    REL_PRACTICED_BY,
    REL_PREREQUISITE_OF,
    REL_RESOLVED_TO,
    REL_USES,
)
from app.services.knowledge_graph.store import Neo4jGraph, get_graph

log = logging.getLogger(__name__)

# 图库异常里可能带出内网地址、Cypher 语句和驱动细节，不能落到任务结果里。
# 完整异常仍由 log.exception 留在后端日志。
_GRAPH_INTERNAL_ERROR_RE = re.compile(
    r"GraphError|Cypher 执行失败|Neo4j|IPv4Address|ResolvedIPv4Address"
    r"|defunct connection|bolt://|neo4j://|\b(?:\d{1,3}\.){3}\d{1,3}\b",
    re.IGNORECASE,
)
_GRAPH_UNAVAILABLE_MESSAGE = (
    "知识图谱构建失败：图数据库暂时不可用，请稍后重试；若仍失败，请联系管理员。"
)
_GRAPH_UNEXPECTED_MESSAGE = (
    "知识图谱构建失败：处理过程中出现内部错误，请稍后重试；若仍失败，请联系管理员。"
)


def friendly_graph_error(exc: Exception) -> str:
    """把图库/驱动异常转成可对用户展示的原因，不暴露地址与 Cypher。"""
    text = str(exc or "").strip()
    if text and _GRAPH_INTERNAL_ERROR_RE.search(text):
        return _GRAPH_UNAVAILABLE_MESSAGE
    return _GRAPH_UNEXPECTED_MESSAGE

# 任务 result_json["kg"]["status"] 取值（与前端展示约定保持一致）
KG_STATUS_BUILT = "built"
KG_STATUS_FAILED = "failed"
KG_STATUS_DISABLED = "disabled"

_MAX_NAME_CHARS = 80

_SYSTEM_PROMPT = """你是产教融合课程知识图谱的抽取引擎。从给定的材料（培养方案 / 课程大纲 / 实训指导书 / 音视频转写文稿）中抽取课程结构化信息。

【实体与关系（只能用这些，不得发明新类型）】
实体：
- CourseInstance：课程（属性 name, course_code, credit）
- KnowledgePoint：课程内知识点（属性 name）
- PracticumProject：配套实训项目（属性 name, duration_hours）
- ToolTechnology：实训使用的工具/框架/软件（属性 name, version）
关系：
- CONTAINS：课程 包含 知识点
- PRACTICED_BY：课程 配套 实训项目
- USES：实训项目 使用 工具
- PREREQUISITE_OF：课程A 是 课程B 的先修课

【输出格式】只输出一个 JSON 对象，不要解释文字或代码块标记：
{
  "courses": [{"name": "课程名", "course_code": "课程代码（没有可省略）", "credit": "学分（没有可省略）"}],
  "knowledge_points": [{"course": "所属课程名", "name": "知识点名"}],
  "practicums": [{"course": "所属课程名", "name": "实训项目名", "duration_hours": "学时数（数字，没有可省略）"}],
  "tools": [{"practicum": "所属实训名", "name": "工具名", "version": "版本（可省略）"}],
  "prerequisites": [{"course": "先修课程名", "next_course": "后续课程名"}]
}

【要求】
1. 只抽取文档明确表达的内容，不推测；文档是单门课程时 courses 只输出一门。
2. 实体名用规范简称（去掉编号与修饰）；同一实体只输出一次。
3. 关系两端的实体名必须能在对应列表中找到。
4. 没有可抽取内容时输出 {"courses": [], "knowledge_points": [], "practicums": [], "tools": [], "prerequisites": []}。
5. 材料可能是音视频的语音转写文稿：行首的 `[时间戳]`、说话人标签（如「张三：」）以及「画面描述」「关键帧」表格都只是来源标记，不是课程内容，实体名里不得包含它们；转写是口语，同一知识点被反复提到时只输出一次。"""


# 转写文稿的行首时间戳（`[00:01:23]` / `00:01:23`）。音视频导入时正文是
# `[时间戳] 说话人：正文` 的形式，LLM 偶尔会把时间戳连同正文一起当名字返回；
# 实体名不可能以时间戳开头，所以在入库前无条件剥掉，不依赖提示词的遵从度
_TIMESTAMP_PREFIX = re.compile(r"^\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s*")


def _norm_name(raw: object) -> str:
    text = str(raw or "").strip().strip("《》\"'“”‘’()（）")
    text = _TIMESTAMP_PREFIX.sub("", text)
    text = re.sub(r"\s+", "", text)
    return text[:_MAX_NAME_CHARS]


# ═══════════════════════ LLM 抽取（动态层结构） ═══════════════════════════


def _resolve_llm(db, config: Optional[dict] = None, *, tenant_id: Optional[int] = None):
    """图谱抽取用的大模型。

    导入向导里用户可以给「知识图谱」单独指定一个深度思考模型
    （config 的 kg_model_id）；不指定就用默认记录 ——
    和知识概览同一个约定，模型被删/停用时由 resolve_chat_llm 回落默认。

    `tenant_id` 决定归属：图谱写进的是租户自己的库，模型也得用同租户的。
    """
    from app.services.rag_chat_service import resolve_chat_llm

    raw = (config or {}).get("kg_model_id")
    try:
        model_id = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        # 值不合法就当没指定：走默认记录，比让整个图谱抽取失败划算
        model_id = None
    return resolve_chat_llm(db, model_id, tenant_id=tenant_id)


def _chat_text(messages: list[dict], *, api_base: str, api_key: str, model: str) -> str:
    """同步对话调用：按地址路由三家 SDK / OpenAI 兼容端点（与摘要服务同构）。"""
    from app.services import dashscope_client, endpoint_router, volces_client, zhipu_client

    # 一次判定给出协议归属，再按归属取 SDK 模块。原来这里用 `id(probe)` 反查
    # 模块，只为把 probe 串成一条链；判据统一到 endpoint_router 后就不需要了
    client_mod = {
        endpoint_router.KIND_DASHSCOPE_NATIVE: dashscope_client,
        endpoint_router.KIND_ZHIPU: zhipu_client,
        endpoint_router.KIND_VOLCES: volces_client,
    }.get(endpoint_router.classify(api_base).kind)
    if client_mod is not None:
        text, _ = client_mod.text_generation(
            messages, model=model, api_key=api_key, api_base=api_base,
            temperature=0.1,
        )
        return text
    endpoint = api_base.rstrip("/") + "/chat/completions"
    body: dict = {"model": model, "messages": messages, "stream": False,
                  "temperature": 0.1}
    # 只在显式配置了上限时才带 max_tokens：推理模型的思考 token 也算在额度里，
    # 压得太低会把 JSON 截断成解析失败，默认不设（见 config.KG_LLM_MAX_TOKENS）
    if settings.KG_LLM_MAX_TOKENS > 0:
        body["max_tokens"] = settings.KG_LLM_MAX_TOKENS
    response = httpx.post(
        endpoint,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {api_key}"},
        json=body,
        timeout=settings.KG_LLM_TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()
    choices = payload.get("choices") or []
    message = choices[0].get("message") if choices else {}
    content = message.get("content") if isinstance(message, dict) else None
    text = str(content or "").strip()
    if not text:
        raise RuntimeError("图谱抽取模型返回了空内容")
    return text


def _parse_json(text: str) -> dict:
    raw = text.strip()
    candidates = [raw]
    fenced = re.search(r"```(?:json)?\s*(.+?)```", raw, re.DOTALL)
    if fenced:
        candidates.append(fenced.group(1).strip())
    first, last = raw.find("{"), raw.rfind("}")
    if first >= 0 and last > first:
        candidates.append(raw[first:last + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    raise ValueError(f"抽取输出不是合法 JSON：{raw[:200]}")


@dataclass
class CourseExtraction:
    """LLM 抽取结果（干净化后）。"""

    courses: list[dict] = field(default_factory=list)
    knowledge_points: list[dict] = field(default_factory=list)
    practicums: list[dict] = field(default_factory=list)
    tools: list[dict] = field(default_factory=list)
    prerequisites: list[dict] = field(default_factory=list)
    # LLM 抽取里**逐批失败**的原因（重试完仍失败的那些批次）。
    # 以前只写一条 warning：全部批次失败才抛异常，部分失败则完全静默 ——
    # 用户看到图谱建出来了，并不知道它缺了几批内容。现在原样回传到任务结果里。
    errors: list[str] = field(default_factory=list)
    # 结果被服务端上限截断等非失败提示（例如节点数超过 KG_MAX_NODES_PER_DOC）
    warnings: list[str] = field(default_factory=list)

    @property
    def node_count(self) -> int:
        return (len(self.courses) + len(self.knowledge_points)
                + len(self.practicums) + len(self.tools))

    @property
    def edge_count(self) -> int:
        return (len(self.knowledge_points) + len(self.practicums)
                + len(self.tools) + len(self.prerequisites))


def _clean_extraction(payload: dict) -> CourseExtraction:
    """白名单清洗：非法名字丢弃，关系端点必须落在实体清单内。"""
    extraction = CourseExtraction()
    course_names: set[str] = set()
    for item in payload.get("courses") or []:
        if not isinstance(item, dict):
            continue
        name = _norm_name(item.get("name"))
        if not name or name in course_names:
            continue
        course_names.add(name)
        extraction.courses.append({
            "name": name,
            "course_code": str(item.get("course_code") or "")[:32],
            "credit": item.get("credit"),
        })
    practicum_names: set[str] = set()
    for item in payload.get("practicums") or []:
        if not isinstance(item, dict):
            continue
        name = _norm_name(item.get("name"))
        course = _norm_name(item.get("course"))
        if not name or course not in course_names or name in practicum_names:
            continue
        try:
            hours = int(float(item.get("duration_hours") or 0)) or None
        except (TypeError, ValueError):
            hours = None
        practicum_names.add(name)
        extraction.practicums.append(
            {"name": name, "course": course, "duration_hours": hours})
    kp_names: set[tuple[str, str]] = set()
    for item in payload.get("knowledge_points") or []:
        if not isinstance(item, dict):
            continue
        name = _norm_name(item.get("name"))
        course = _norm_name(item.get("course"))
        if not name or course not in course_names or (course, name) in kp_names:
            continue
        kp_names.add((course, name))
        extraction.knowledge_points.append({"course": course, "name": name})
    for item in payload.get("tools") or []:
        if not isinstance(item, dict):
            continue
        name = _norm_name(item.get("name"))
        practicum = _norm_name(item.get("practicum"))
        if not name or practicum not in practicum_names:
            continue
        extraction.tools.append({"practicum": practicum, "name": name,
                                 "version": str(item.get("version") or "")[:32]})
    for item in payload.get("prerequisites") or []:
        if not isinstance(item, dict):
            continue
        course = _norm_name(item.get("course"))
        nxt = _norm_name(item.get("next_course"))
        if (course and nxt and course != nxt
                and course in course_names and nxt in course_names):
            extraction.prerequisites.append({"course": course, "next": nxt})
    return extraction


def _apply_limits(extraction: CourseExtraction) -> None:
    """按配置裁剪单文档的实体/关系数量，并把裁剪情况写进 warnings。

    顺序：先裁工具、再裁实训、再裁知识点，最后才裁课程；裁完统一过滤悬空引用，
    保证不会留下指向已删除课程的边。
    """
    max_nodes = int(settings.KG_MAX_NODES_PER_DOC or 0)
    if max_nodes > 0 and extraction.node_count > max_nodes:
        overflow = extraction.node_count - max_nodes
        for attr in ("tools", "practicums", "knowledge_points"):
            items = getattr(extraction, attr)
            cut = min(overflow, len(items))
            if cut:
                del items[-cut:]
                overflow -= cut
            if overflow <= 0:
                break
        if overflow > 0 and extraction.courses:
            cut = min(overflow, len(extraction.courses))
            del extraction.courses[-cut:]
            overflow -= cut
        extraction.warnings.append(
            f"实体数量超过上限 {max_nodes}，已截断部分内容"
        )

    # 裁完节点后过滤引用，避免出现指向已删除实体的边
    course_names = {course["name"] for course in extraction.courses}
    practicum_names = {item["name"] for item in extraction.practicums}
    extraction.knowledge_points = [
        kp for kp in extraction.knowledge_points if kp["course"] in course_names
    ]
    extraction.practicums = [
        p for p in extraction.practicums if p["course"] in course_names
    ]
    extraction.tools = [
        t for t in extraction.tools if t["practicum"] in practicum_names
    ]
    extraction.prerequisites = [
        p
        for p in extraction.prerequisites
        if p["course"] in course_names and p["next"] in course_names
    ]

    max_edges = int(settings.KG_MAX_EDGES_PER_DOC or 0)
    if max_edges > 0 and extraction.edge_count > max_edges:
        overflow = extraction.edge_count - max_edges
        # 先裁先修关系，再裁工具/实训/知识点（按对主干的贡献从低到高）
        for attr in ("prerequisites", "tools", "practicums", "knowledge_points"):
            items = getattr(extraction, attr)
            cut = min(overflow, len(items))
            if cut:
                del items[-cut:]
                overflow -= cut
            if overflow <= 0:
                break
        extraction.warnings.append(
            f"关系数量超过上限 {max_edges}，已截断部分内容"
        )


def _build_batches(markdown: str, config: dict) -> tuple[list[str], dict]:
    """把正文按 KG_CHARS_PER_CALL 攒批，并返回覆盖范围。

    超过 KG_MAX_CALLS_PER_DOC 的尾部不再送模型；coverage 让前端能明确告诉
    用户“图谱只覆盖了全文的一部分”，而不是静默少抽。
    """
    from app.services import text_chunker

    options = text_chunker.options_from_config(config)
    chunks = text_chunker.chunk_markdown(markdown, options)
    per_call = settings.KG_CHARS_PER_CALL
    batches, current, size = [], [], 0
    for chunk in chunks:
        if current and size + len(chunk.text) > per_call:
            batches.append("\n\n".join(current))
            current, size = [], 0
        current.append(chunk.text)
        size += len(chunk.text)
    if current:
        batches.append("\n\n".join(current))

    cap = max(1, int(settings.KG_MAX_CALLS_PER_DOC or 1))
    used = batches[:cap]
    total_chars = sum(len(chunk.text) for chunk in chunks)
    covered_chars = sum(len(batch) for batch in used)
    coverage = {
        "total_chars": total_chars,
        "covered_chars": covered_chars,
        "batches_total": len(batches),
        "batches_used": len(used),
        "truncated": len(batches) > len(used),
    }
    return used, coverage


def extract_course_structure(
    db, *, task_id: str, filename: str, markdown: str, config: dict,
    progress: Optional[Callable] = None,
    tenant_id: Optional[int] = None,
) -> tuple[CourseExtraction, str, dict]:
    """LLM 抽取课程结构，返回（干净化结果, 模型名, 覆盖范围）。失败抛异常由上层兜底。"""
    batches, coverage = _build_batches(markdown, config)
    if not batches:
        raise RuntimeError("文档没有可抽取的正文")

    llm = _resolve_llm(db, config, tenant_id=tenant_id)
    merged = CourseExtraction()
    failures = 0
    for index, batch in enumerate(batches, start=1):
        if progress:
            progress("graph_building", 92,
                     f"正在抽取课程图谱（第 {index}/{len(batches)} 批）")
        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": f"【文件名】{filename}\n\n【正文】\n{batch}"},
        ]
        last_error: Optional[Exception] = None
        for _attempt in range(settings.KG_LLM_MAX_RETRIES + 1):
            try:
                text = _chat_text(messages, api_base=llm.api_base,
                                  api_key=llm.api_key, model=llm.model)
                partial = _clean_extraction(_parse_json(text))
                merged.courses.extend(partial.courses)
                merged.knowledge_points.extend(partial.knowledge_points)
                merged.practicums.extend(partial.practicums)
                merged.tools.extend(partial.tools)
                merged.prerequisites.extend(partial.prerequisites)
                last_error = None
                break
            except (RuntimeError, ValueError, httpx.HTTPError) as exc:
                # httpx 的异常链是 ReadTimeout -> TimeoutException -> TransportError
                # -> HTTPError -> Exception，**不是 RuntimeError 也不是 ValueError**，
                # 只写前两者的话「网络抖动兜底」形同虚设：抖一次直接失败，
                # 一次重试都不会发生（KG_LLM_MAX_RETRIES 成了死配置）
                last_error = exc
                time.sleep(1)
        if last_error is not None:
            failures += 1
            message = (f"第 {index}/{len(batches)} 批抽取失败："
                       f"{type(last_error).__name__}: {last_error}")
            merged.errors.append(message[:300])
            log.warning("图谱抽取批次失败（跳过）：task_id=%s 批次=%d 原因=%s",
                        task_id, index, last_error)
    if not merged.node_count and failures == len(batches):
        raise RuntimeError(
            f"全部 {len(batches)} 个批次的图谱抽取都失败：{last_error}")
    _apply_limits(merged)
    return merged, llm.model, coverage


# ═══════════════════════ 写入（写锁规范 + 幂等） ══════════════════════════


def _ids(kb_id: int) -> dict[str, str]:
    return {
        "major": f"kb{kb_id}:program",
        "course": "kb{kb}:course:{name}",
        "kp": "kb{kb}:kp:{name}",
        "practicum": "kb{kb}:practicum:{name}",
        "tool": "kb{kb}:tool:{name}",
    }


def ingest_extraction(
    *, tenant_id: int, kb_id: int, task_id: str, kb_name: str,
    extraction: CourseExtraction,
    alignments: Optional[list[AlignmentResult]] = None,
) -> dict[str, int]:
    """把抽取结果写入图库（幂等：先清本任务 provenance 的关系与孤立节点）。"""
    graph = get_graph()
    key = _ids(kb_id)

    def course_id(name: str) -> str:
        return key["course"].format(kb=kb_id, name=name)

    def kp_id(name: str) -> str:
        return key["kp"].format(kb=kb_id, name=name)

    def practicum_id(name: str) -> str:
        return key["practicum"].format(kb=kb_id, name=name)

    def tool_id(name: str) -> str:
        return key["tool"].format(kb=kb_id, name=name)

    counts = {"nodes": 0, "edges": 0, "aligned": 0}
    _ingest_neo4j(graph, tenant_id, kb_id, task_id, kb_name, extraction,
                  alignments or [], key, counts)
    log.info("图谱 ETL 完成：tenant=%s kb=%s task=%s %s",
             tenant_id, kb_id, task_id, counts)
    return counts


def _ingest_neo4j(graph: Neo4jGraph, tenant_id: int, kb_id: int, task_id: str,
                  kb_name: str, extraction: CourseExtraction,
                  alignments: list[AlignmentResult], key: dict,
                  counts: dict) -> None:
    """把一次抽取写进 Neo4j（幂等）。

    两个属性**必须写**，都是踩过坑的：

    1. **关系上要写 tenant_id**：读取侧 `Neo4jGraph.all_rels` 按 `r.tenant_id = $t`
       过滤，只写 task_id 的关系会「写得进、读不出」——图里明明有边，接口却返回空，
       前端只能看到一堆孤立的点（实测库里有 410 条关系、接口返 0 条）。
    2. **节点上要写 task_id**：任务级图谱接口（`GET /knowledge/{kb}/import-tasks/
       {task}/graph`）是按 `n.task_id` 挑出本任务节点的，没有这个属性就一个节点都
       选不出来；按 provenance 的清理也依赖它回收孤立节点。
    """
    # 幂等清理：只删本任务 provenance 的关系，孤立动态节点一并回收。
    # 人工复核建的对标边（source='review'）不能删：队列记录跨任务存活，
    # 一次重跑就把人确认过的结论抹掉，等于复核白做。
    graph.run(
        "MATCH ()-[r {task_id: $t}]->() "
        "WHERE coalesce(r.source, '') <> 'review' DELETE r", t=task_id)
    graph.run(
        "MATCH (n) WHERE n.task_id = $t AND NOT (n)--() DELETE n", t=task_id)

    # 专业（动态层 MERGE）
    graph.run(
        f"MERGE (p:{LABEL_PROGRAM_MAJOR} {{id: $id, tenant_id: $tn}}) "
        "SET p.name = $name, p.grade_year = $grade, p.task_id = $task",
        id=key["major"].format(kb=kb_id, name=""), tn=tenant_id,
        name=kb_name or f"知识库 {kb_id}", grade="", task=task_id,
    )
    counts["nodes"] += 1

    for course in extraction.courses:
        graph.run(
            f"MERGE (c:{LABEL_COURSE_INSTANCE} {{id: $id, tenant_id: $tn}}) "
            "SET c.name=$name, c.course_code=$code, c.credit=$credit, c.task_id=$task",
            id=f"kb{kb_id}:course:{course['name']}", tn=tenant_id,
            name=course["name"], code=course.get("course_code", ""),
            credit=course.get("credit"), task=task_id)
        graph.run(
            f"MATCH (p:{LABEL_PROGRAM_MAJOR} {{id: $pid, tenant_id: $tn}}) "
            f"MATCH (c:{LABEL_COURSE_INSTANCE} {{id: $cid, tenant_id: $tn}}) "
            f"MERGE (p)-[r:{REL_HAS_COURSE}]->(c) SET r.task_id=$task, r.tenant_id=$tn",
            pid=key["major"].format(kb=kb_id, name=""),
            cid=f"kb{kb_id}:course:{course['name']}", tn=tenant_id, task=task_id)
        counts["nodes"] += 1
        counts["edges"] += 1

    for kp in extraction.knowledge_points:
        graph.run(
            f"MERGE (k:{LABEL_KNOWLEDGE_POINT} {{id: $id, tenant_id: $tn}}) "
            "SET k.name=$name, k.task_id=$task",
            id=f"kb{kb_id}:kp:{kp['name']}", tn=tenant_id, name=kp["name"],
            task=task_id)
        graph.run(
            f"MATCH (c:{LABEL_COURSE_INSTANCE} {{id: $cid, tenant_id: $tn}}) "
            f"MATCH (k:{LABEL_KNOWLEDGE_POINT} {{id: $kid, tenant_id: $tn}}) "
            f"MERGE (c)-[r:{REL_CONTAINS}]->(k) SET r.task_id=$task, r.tenant_id=$tn",
            cid=f"kb{kb_id}:course:{kp['course']}",
            kid=f"kb{kb_id}:kp:{kp['name']}", tn=tenant_id, task=task_id)
        counts["nodes"] += 1
        counts["edges"] += 1

    for practicum in extraction.practicums:
        graph.run(
            f"MERGE (pp:{LABEL_PRACTICUM_PROJECT} {{id: $id, tenant_id: $tn}}) "
            "SET pp.name=$name, pp.duration_hours=$hours, pp.task_id=$task",
            id=f"kb{kb_id}:practicum:{practicum['name']}", tn=tenant_id,
            name=practicum["name"], hours=practicum.get("duration_hours"),
            task=task_id)
        graph.run(
            f"MATCH (c:{LABEL_COURSE_INSTANCE} {{id: $cid, tenant_id: $tn}}) "
            f"MATCH (pp:{LABEL_PRACTICUM_PROJECT} {{id: $pid, tenant_id: $tn}}) "
            f"MERGE (c)-[r:{REL_PRACTICED_BY}]->(pp) SET r.task_id=$task, r.tenant_id=$tn",
            cid=f"kb{kb_id}:course:{practicum['course']}",
            pid=f"kb{kb_id}:practicum:{practicum['name']}",
            tn=tenant_id, task=task_id)
        counts["nodes"] += 1
        counts["edges"] += 1

    for tool in extraction.tools:
        graph.run(
            f"MERGE (t:{LABEL_TOOL_TECHNOLOGY} {{id: $id, tenant_id: $tn}}) "
            "SET t.name=$name, t.version=$version, t.task_id=$task",
            id=f"kb{kb_id}:tool:{tool['name']}", tn=tenant_id,
            name=tool["name"], version=tool.get("version", ""), task=task_id)
        graph.run(
            f"MATCH (pp:{LABEL_PRACTICUM_PROJECT} {{id: $pid, tenant_id: $tn}}) "
            f"MATCH (t:{LABEL_TOOL_TECHNOLOGY} {{id: $tid, tenant_id: $tn}}) "
            f"MERGE (pp)-[r:{REL_USES}]->(t) SET r.task_id=$task, r.tenant_id=$tn",
            pid=f"kb{kb_id}:practicum:{tool['practicum']}",
            tid=f"kb{kb_id}:tool:{tool['name']}", tn=tenant_id, task=task_id)
        counts["nodes"] += 1
        counts["edges"] += 1

    for pre in extraction.prerequisites:
        graph.run(
            f"MATCH (a:{LABEL_COURSE_INSTANCE} {{id: $aid, tenant_id: $tn}}) "
            f"MATCH (b:{LABEL_COURSE_INSTANCE} {{id: $bid, tenant_id: $tn}}) "
            f"MERGE (a)-[r:{REL_PREREQUISITE_OF}]->(b) SET r.task_id=$task, r.tenant_id=$tn",
            aid=f"kb{kb_id}:course:{pre['course']}",
            bid=f"kb{kb_id}:course:{pre['next']}", tn=tenant_id, task=task_id)
        counts["edges"] += 1

    # 向量对齐桥梁：静态层 IndustrySkillConcept **只 MATCH**（写锁规范），
    # 命中的知识点建 RESOLVED_TO（关系 MERGE 不对静态节点加排他锁）。
    # ⚠️ 静态本体概念全平台共享（方案 B）：MATCH c 只按 id 匹配，不限制 tenant_id；
    # 源端知识点 k 和关系 r 严格绑定当前租户 tenant_id
    for alignment in alignments:
        if not alignment.matched or not alignment.concept_id:
            continue
        graph.run(
            f"MATCH (c:IndustrySkillConcept {{id: $cid}}) "
            f"MATCH (k:{LABEL_KNOWLEDGE_POINT} {{id: $kid, tenant_id: $tn}}) "
            f"MERGE (k)-[r:{REL_RESOLVED_TO}]->(c) "
            "SET r.task_id=$task, r.tenant_id=$tn, r.similarity=$sim",
            cid=alignment.concept_id, kid=alignment.kp_node_id,
            tn=tenant_id, task=task_id, sim=alignment.similarity)
        counts["aligned"] += 1
        counts["edges"] += 1


# ═══════════════════════ 流水线入口（导入后置任务） ═══════════════════════


def _alignment_summary(alignments: list[AlignmentResult],
                       pending_count: Optional[int]) -> dict:
    """任务结果里的对齐摘要：优先让「降级」这件事可见。

    `aligned` 只说明命中多少，说不清为什么少；`status=degraded` + `reason`
    才是「向量服务挂了 / 概念库没灌」时的可操作信息。
    """
    reasons = sorted({
        a.degrade_reason for a in alignments if a.degraded and a.degrade_reason
    })
    return {
        "status": "degraded" if reasons else "ok",
        "reason": "；".join(reasons)[:300],
        "total": len(alignments),
        "aligned": sum(1 for a in alignments if a.matched),
        "pending_review": pending_count,
    }


def build_for_task(
    db, *, task, markdown: str, config: dict, tenant_id: int,
    progress: Optional[Callable] = None,
) -> dict:
    """导入流水线的图谱后置任务：抽取 -> 对齐 -> ETL。返回 result_json["kg"]。

    独立兜底：本函数自身不抛异常（失败转 failed 状态），调用方
    （import_task_service）另有外层保险，双重保证不打断向量化主流程。
    """
    try:
        extraction, model, coverage = extract_course_structure(
            db, task_id=task.task_id, filename=task.filename,
            markdown=markdown, config=config, progress=progress,
            tenant_id=tenant_id)
        # 逐批抽取失败的原因：不能只躺在日志里，要跟着任务结果一起暴露
        errors: list[str] = list(extraction.errors)
        warnings: list[str] = list(extraction.warnings)
        if coverage.get("truncated"):
            warnings.append(
                f"图谱只覆盖了正文前 {coverage['covered_chars']} / "
                f"{coverage['total_chars']} 字（达到单文档批数上限 "
                f"{settings.KG_MAX_CALLS_PER_DOC}），后续内容未参与抽取"
            )

        # 对齐桥梁：知识点文本 -> IndustrySkillConcept（>= 阈值命中）
        kp_texts = [kp["name"] for kp in extraction.knowledge_points]
        alignments = resolve_texts(kp_texts, tenant_id=tenant_id)
        # 回填每个对齐结果对应的图节点 id，供 ETL 建 RESOLVED_TO
        for kp, alignment in zip(extraction.knowledge_points, alignments):
            alignment.kp_node_id = f"kb{task.kb_id}:kp:{kp['name']}"

        # 没命中的知识点（不管有没有候选）进「待人工复核」队列（以前直接丢弃）。
        # 入队失败不算图谱失败：它只是丢了复核线索，图本身是好的
        pending_count: Optional[int] = None
        try:
            from app.services.knowledge_graph import alignment_queue

            pending_count = alignment_queue.enqueue_pending(
                db, tenant_id=tenant_id, kb_id=task.kb_id,
                task_id=task.task_id, alignments=alignments)
        except Exception as exc:  # noqa: BLE001 - 入队失败不拖垮图谱构建
            log.warning("对齐候选入队失败：task_id=%s %s", task.task_id, exc)
            errors.append(f"对齐候选入队失败：{type(exc).__name__}: {exc}"[:300])

        from app.models.knowledge import KnowledgeBase

        kb = db.get(KnowledgeBase, task.kb_id)
        counts = ingest_extraction(
            tenant_id=tenant_id, kb_id=task.kb_id, task_id=task.task_id,
            kb_name=getattr(kb, "name", "") if kb is not None else "",
            extraction=extraction, alignments=alignments)
        payload: dict = {
            "status": KG_STATUS_BUILT,
            "node_count": counts["nodes"],
            "edge_count": counts["edges"],
            "aligned": counts["aligned"],
            "pending_review": pending_count,
            "model": model,
            "store": get_graph().driver_name,
            "errors": errors,
            "warnings": warnings,
            "coverage": coverage,
            # 对齐链路是否降级跑完：向量服务不可用 / 静态概念库为空时，
            # `aligned` 会异常低，但任务本身仍然是 built —— 前端必须能看见原因。
            "alignment": _alignment_summary(alignments, pending_count),
        }
        # 全局宏观图谱：与微观图谱**同一次触发**（同一趟 enable_kg），
        # 喂的是这次抽出来的课程结构（见 global_graph.importer 的说明）
        from app.services.global_graph import importer as gg_importer

        global_payload = gg_importer.build_for_task(
            db, tenant_id=tenant_id, extraction=extraction)
        if global_payload is not None:
            payload["global"] = global_payload
        return payload
    except Exception as exc:  # noqa: BLE001 - 图谱失败绝不拖垮主流程
        log.exception("知识图谱构建失败：task_id=%s", task.task_id)
        message = friendly_graph_error(exc)
        return {"status": KG_STATUS_FAILED,
                "error": message,
                "errors": [message]}


def cleanup_task(task_id: str) -> None:
    """任务删除时清理它的图谱 provenance（失败只记日志）。

    与幂等重跑不同，这里连 source='review' 的对标边一起删：任务本身没了，
    留着它的知识点节点和人工确认的边只会成为指向已删除文档的悬挂数据。
    """
    try:
        get_graph().run(
            "MATCH ()-[r {task_id: $t}]->() DELETE r WITH count(r) AS _ "
            "MATCH (n) WHERE n.task_id = $t AND NOT (n)--() DELETE n", t=task_id)
    except Exception:  # noqa: BLE001
        log.warning("图谱 provenance 清理失败：task_id=%s", task_id, exc_info=True)
