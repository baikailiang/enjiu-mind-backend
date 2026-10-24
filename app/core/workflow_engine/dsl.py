"""
工作流图 DSL：解析、结构校验、环检测、连接合法性校验。

DSL 结构（graph_dsl JSON）：
{
    "version": "1.0",
    "nodes": [
        {"id": "start_1", "type": "start", "title": "开始",
         "position": {"x": 80, "y": 200}, "data": {...}}
    ],
    "edges": [
        {"id": "edge_1", "source": "start_1", "target": "llm_1", "sourceHandle": null}
    ],
    "features": {}
}

约定：
- sourceHandle 仅 if_else 节点使用（"case-<case_id>" 或 "else"），其余节点必须为 null；
- start 节点只能作为源头，end 节点只能作为目标；
- 每张图必须恰好 1 个 start 节点。
"""
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

from app.core.workflow_engine.extractor_schema import (
    ExtractorConfigError,
    validate_extractor_config,
)

# 支持的节点类型（与前端 registry 保持一致）
NODE_TYPES = {
    "start",
    "end",
    "llm",
    "code",
    "http_request",
    "if_else",
    "variable_aggregator",
    "template",
    "knowledge_retrieval",
    # ---- Milestone 2：Dify 生态对齐 ----
    "iteration",
    "variable_assigner",
    "question_classifier",
    "parameter_extractor",
    "document_extractor",
    "list_operator",
    "tool_call",
    "answer",
}

# 保留节点 ID（全局变量命名空间）
RESERVED_NODE_IDS = {"_global"}

# ---- 图规模上限（DoS 防护，审计 #11）----
# DSL 会整份落库、整份解析，调度器还要为每个节点反复查询邻接关系；
# 迭代节点的子图又会在校验时递归展开。没有上限时，一份超大 DSL 就能让
# 「保存 / 导入 / 发布 / 运行」全链路卡死，且成本全部落在服务端。
# 上限取「正常编排够用、异常输入立刻拒绝」的量级，超限时给出可读的中文错误。
MAX_GRAPH_NODES = 300
MAX_GRAPH_EDGES = 1000
# 迭代子图嵌套层数上限。校验是递归的（parse_graph -> validate_graph ->
# _validate_node_config -> parse_graph），不设限时深嵌套子图会把递归栈打爆。
# 语义：顶层图为第 0 层，子图最深可到第 MAX_ITERATION_DEPTH 层。
MAX_ITERATION_DEPTH = 3

_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


class WorkflowDSLError(ValueError):
    """DSL 非法（结构/引用/环），message 面向最终用户。"""


@dataclass
class NodeSpec:
    """图中的节点。"""

    id: str
    type: str
    title: str
    position: dict[str, float]
    data: dict[str, Any] = field(default_factory=dict)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)


@dataclass
class EdgeSpec:
    """图中的边。"""

    id: str
    source: str
    target: str
    source_handle: Optional[str] = None


@dataclass
class GraphSpec:
    """解析后的图。"""

    nodes: dict[str, NodeSpec]
    edges: list[EdgeSpec]
    start_id: str
    end_ids: list[str]
    features: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # 邻接索引：outgoing / incoming 原先每次调用都要线性扫过**整张图的全部边**。
        # 而它们处在热路径上——原生引擎的调度循环每一轮都为每个节点问一遍后继、
        # 拓扑排序与环检测的内层循环也在问——节点一多就是 O(N·E) 的重复扫描。
        # 图在 parse_graph 之后不再变更（全仓没有就地改 edges / nodes 的代码，见
        # GraphSpec 构造点），所以在构造时建一次 节点 -> 边 的索引即可。
        out_index: dict[str, list[EdgeSpec]] = {nid: [] for nid in self.nodes}
        in_index: dict[str, list[EdgeSpec]] = {nid: [] for nid in self.nodes}
        for edge in self.edges:
            # 用 setdefault 兜底：边上引用了 nodes 之外的节点时（非法 DSL，parse_graph
            # 会在更早的步骤拒绝）也不会在这里抛 KeyError。
            out_index.setdefault(edge.source, []).append(edge)
            in_index.setdefault(edge.target, []).append(edge)
        self._out_index = out_index
        self._in_index = in_index

    def outgoing(self, node_id: str) -> list[EdgeSpec]:
        """该节点的出边。返回内部索引本身，**调用方不得就地修改**（next_nodes 会另建列表）。"""
        return self._out_index.get(node_id, [])

    def incoming(self, node_id: str) -> list[EdgeSpec]:
        """该节点的入边。返回内部索引本身，**调用方不得就地修改**。"""
        return self._in_index.get(node_id, [])

    def next_nodes(self, node_id: str, branch: Optional[str] = None) -> list[str]:
        """给定节点执行后（branch = if_else 选中的 sourceHandle）应激活的后继节点。"""
        result = []
        for e in self.outgoing(node_id):
            if e.source_handle is not None and e.source_handle != branch:
                continue
            result.append(e.target)
        return result

    def node(self, node_id: str) -> NodeSpec:
        return self.nodes[node_id]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": "1.0",
            "nodes": [
                {
                    "id": n.id,
                    "type": n.type,
                    "title": n.title,
                    "position": n.position,
                    "data": n.data,
                }
                for n in self.nodes.values()
            ],
            "edges": [
                {"id": e.id, "source": e.source, "target": e.target, "sourceHandle": e.source_handle}
                for e in self.edges
            ],
            "features": self.features,
        }


def parse_graph(
    dsl: Optional[dict[str, Any]],
    *,
    require_node_config: bool = True,
    _depth: int = 0,
) -> GraphSpec:
    """把原始 DSL dict 解析为 GraphSpec，失败抛 WorkflowDSLError。

    require_node_config=False 时**只跳过逐节点的配置完整性检查**（如「LLM 未配置模型」），
    结构校验、开始节点数量、连线方向/分支端点、成环检测全部照常执行。
    这个开关只给「写草稿」用，详见 validate_graph 的说明。

    _depth 是迭代子图的递归层数（顶层图 0），由 validate_graph 内部透传，
    调用方不需要传。超过 MAX_ITERATION_DEPTH 时直接拒绝。
    """
    if not isinstance(dsl, dict):
        raise WorkflowDSLError("图 DSL 必须是对象")
    if _depth > MAX_ITERATION_DEPTH:
        raise WorkflowDSLError(
            f"迭代子图嵌套层数超过上限 {MAX_ITERATION_DEPTH} 层，请拆分成多个工作流"
        )

    raw_nodes = dsl.get("nodes")
    raw_edges = dsl.get("edges", [])
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise WorkflowDSLError("图 DSL 缺少 nodes 或 nodes 为空")
    if not isinstance(raw_edges, list):
        raise WorkflowDSLError("图 DSL 的 edges 必须是数组")
    # 规模上限放在逐项遍历之前：拒绝一份超大 DSL 的成本必须远低于解析它的成本
    if len(raw_nodes) > MAX_GRAPH_NODES:
        raise WorkflowDSLError(
            f"图规模超限：节点数 {len(raw_nodes)} 超过上限 {MAX_GRAPH_NODES}"
        )
    if len(raw_edges) > MAX_GRAPH_EDGES:
        raise WorkflowDSLError(
            f"图规模超限：连线数 {len(raw_edges)} 超过上限 {MAX_GRAPH_EDGES}"
        )

    nodes: dict[str, NodeSpec] = {}
    start_ids: list[str] = []
    end_ids: list[str] = []

    for raw in raw_nodes:
        if not isinstance(raw, dict):
            raise WorkflowDSLError("nodes 中存在非对象项")
        node_id = raw.get("id")
        node_type = raw.get("type")
        if not node_id or not isinstance(node_id, str) or not _NODE_ID_RE.match(node_id):
            raise WorkflowDSLError(f"非法节点 ID：{node_id!r}（仅允许字母/数字/下划线/中划线，长度 1-64）")
        if node_id in RESERVED_NODE_IDS:
            raise WorkflowDSLError(f"节点 ID {node_id!r} 为系统保留 ID")
        if node_id in nodes:
            raise WorkflowDSLError(f"节点 ID 重复：{node_id}")
        if node_type not in NODE_TYPES:
            raise WorkflowDSLError(f"不支持的节点类型：{node_type!r}（节点 {node_id}）")
        title = raw.get("title") or node_type
        position = raw.get("position") or {"x": 0, "y": 0}
        if not isinstance(position, dict):
            raise WorkflowDSLError(f"节点 {node_id} 的 position 必须是对象")
        data = raw.get("data") or {}
        if not isinstance(data, dict):
            raise WorkflowDSLError(f"节点 {node_id} 的 data 必须是对象")
        nodes[node_id] = NodeSpec(id=node_id, type=node_type, title=str(title), position=position, data=data)
        if node_type == "start":
            start_ids.append(node_id)
        elif node_type == "end":
            end_ids.append(node_id)

    if len(start_ids) != 1:
        raise WorkflowDSLError(f"工作流必须恰好有 1 个开始节点，当前 {len(start_ids)} 个")

    edges: list[EdgeSpec] = []
    seen_edge_ids: set[str] = set()
    for idx, raw in enumerate(raw_edges):
        if not isinstance(raw, dict):
            raise WorkflowDSLError("edges 中存在非对象项")
        edge_id = str(raw.get("id") or f"edge_{idx + 1}")
        if edge_id in seen_edge_ids:
            raise WorkflowDSLError(f"边 ID 重复：{edge_id}")
        seen_edge_ids.add(edge_id)
        source, target = raw.get("source"), raw.get("target")
        if source not in nodes or target not in nodes:
            raise WorkflowDSLError(f"边 {edge_id} 引用了不存在的节点：{source} -> {target}")
        handle = raw.get("sourceHandle") or None
        if handle is not None and not isinstance(handle, str):
            raise WorkflowDSLError(f"边 {edge_id} 的 sourceHandle 必须是字符串或 null")
        edges.append(EdgeSpec(id=edge_id, source=source, target=target, source_handle=handle))

    graph = GraphSpec(
        nodes=nodes,
        edges=edges,
        start_id=start_ids[0],
        end_ids=end_ids,
        features=dsl.get("features") or {},
    )
    validate_graph(graph, require_node_config=require_node_config, _depth=_depth)
    return graph


def validate_graph(
    graph: GraphSpec, *, require_node_config: bool = True, _depth: int = 0
) -> None:
    """结构之外的语义校验：方向、sourceHandle 合法性、节点配置完整性、环。

    require_node_config=False 只用于**保存草稿**：编辑中的图必然存在「刚拖进来还没配好」
    的节点（知识库检索、迭代、变量赋值、文档提取…），若要求配全才能落库，
    自动保存会持续失败、草稿永远存不下去，用户刷新页面就丢工作。
    注意这里**只放行节点配置**这一项 —— 开始节点数量、连线方向、分支端点、成环
    这些结构性规则一律照旧执行，保证存进库的草稿始终是可解析的合法结构。

    运行（runner.parse_graph）与发布（publish_workflow）必须用默认的 True，
    否则没配好的图会被真的跑起来。
    """
    for e in graph.edges:
        src, dst = graph.node(e.source), graph.node(e.target)
        if dst.type == "start":
            raise WorkflowDSLError(f"开始节点 {e.target} 不能作为连线的目标")
        if src.type == "end":
            raise WorkflowDSLError(f"结束节点 {e.source} 不能作为连线的源")
        if src.type not in ("if_else", "question_classifier") and e.source_handle is not None:
            raise WorkflowDSLError(f"只有条件分支/分类节点可以使用分支连线（边 {e.id}）")
        if src.type == "if_else":
            valid_handles = {"else"} | {f"case-{c.get('id')}" for c in (src.get("cases") or []) if isinstance(c, dict) and c.get("id")}
            if e.source_handle not in valid_handles:
                raise WorkflowDSLError(
                    f"条件分支节点 {src.id} 的连线分支 {e.source_handle!r} 不存在（可用：{sorted(valid_handles)}）"
                )
        if src.type == "question_classifier":
            valid_handles = {"else"} | {f"case-{c.get('id')}" for c in (src.get("classes") or []) if isinstance(c, dict) and c.get("id")}
            if e.source_handle not in valid_handles:
                raise WorkflowDSLError(
                    f"分类节点 {src.id} 的连线分支 {e.source_handle!r} 不存在（可用：{sorted(valid_handles)}）"
                )

    if require_node_config:
        for node in graph.nodes.values():
            _validate_node_config(node, _depth=_depth)

    cycle = detect_cycle(graph)
    if cycle:
        raise WorkflowDSLError("图中存在循环依赖：" + " -> ".join(cycle))


def _validate_node_config(node: NodeSpec, *, _depth: int = 0) -> None:
    """节点配置的最小校验（执行前的早期失败）。"""
    data = node.data
    if node.type == "start":
        # trigger 显式为 null = 「还没选触发方式」（新建工作流的初始态，与前端
        # startTriggerOf 的约定一致）。这里只在发布/运行（require_node_config=True）
        # 时拦截：触发方式都没定的图跑起来没有意义；保存草稿不走这条路，
        # 字段缺省的老工作流也按「用户输入」处理，不受影响。
        if data.get("trigger", "user_input") is None:
            raise WorkflowDSLError(f"开始节点 {node.id} 尚未选择触发方式")
    elif node.type == "llm":
        if not str(data.get("model") or "").strip():
            raise WorkflowDSLError(f"LLM 节点 {node.id} 未配置模型")
    elif node.type == "code":
        if not str(data.get("code") or "").strip():
            raise WorkflowDSLError(f"代码节点 {node.id} 未填写代码")
        language = data.get("language", "python3")
        if language not in ("python3", "javascript"):
            raise WorkflowDSLError(f"代码节点 {node.id} 不支持的语言：{language!r}")
    elif node.type == "http_request":
        url = str(data.get("url") or "").strip()
        if not url:
            raise WorkflowDSLError(f"HTTP 节点 {node.id} 未配置 URL")
        if not re.match(r"^https?://", url, re.IGNORECASE):
            raise WorkflowDSLError(f"HTTP 节点 {node.id} 的 URL 必须以 http(s):// 开头")
        method = str(data.get("method") or "GET").upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            raise WorkflowDSLError(f"HTTP 节点 {node.id} 非法的 Method：{method}")
    elif node.type == "knowledge_retrieval":
        kb_id = data.get("kb_id")
        if kb_id in (None, "", 0):
            raise WorkflowDSLError(f"知识库检索节点 {node.id} 未选择知识库")
        query = str(data.get("query") or "").strip()
        if not query:
            raise WorkflowDSLError(f"知识库检索节点 {node.id} 未配置查询变量或检索语句")
        top_k = data.get("top_k")
        if top_k is not None and not isinstance(top_k, int):
            raise WorkflowDSLError(f"知识库检索节点 {node.id} 的 top_k 必须是整数")
    elif node.type == "template":
        if "template" not in data:
            raise WorkflowDSLError(f"模板转换节点 {node.id} 缺少 template 配置")
    elif node.type == "iteration":
        if "items" not in data:
            raise WorkflowDSLError(f"迭代节点 {node.id} 缺少 items 输入配置")
        sub = data.get("subgraph")
        if not isinstance(sub, dict) or not sub.get("nodes"):
            raise WorkflowDSLError(f"迭代节点 {node.id} 未配置子图（subgraph.nodes）")
        # 子图本身也要通过完整校验；带上层数，防止无限深嵌套（审计 #11）
        parse_graph(sub, _depth=_depth + 1)
        policy = data.get("error_policy")
        if policy is not None and policy not in ("terminate", "skip"):
            raise WorkflowDSLError(f"迭代节点 {node.id} 的 error_policy 只能为 terminate/skip")
    elif node.type == "question_classifier":
        if "query" not in data:
            raise WorkflowDSLError(f"分类节点 {node.id} 缺少 query 配置")
        classes = data.get("classes")
        if not isinstance(classes, list) or not classes:
            raise WorkflowDSLError(f"分类节点 {node.id} 至少需要一个分类类别")
        ids = [c.get("id") for c in classes if isinstance(c, dict)]
        if len(ids) != len(classes) or len(set(ids)) != len(ids) or not all(ids):
            raise WorkflowDSLError(f"分类节点 {node.id} 的类别 id 缺失或重复")
    elif node.type == "parameter_extractor":
        if "input" not in data:
            raise WorkflowDSLError(f"参数提取节点 {node.id} 缺少 input 配置")
        # 字段 Schema 的校验与执行器共用 extractor_schema 里的同一份规则：
        # 旧实现这里只看「fields 非空」，于是重复字段名、object/integer 这类非法
        # 类型都能发布成功，直到运行时才报错（而且报的是误导性的「值 X 无法转换」）
        try:
            validate_extractor_config(data)
        except ExtractorConfigError as exc:
            raise WorkflowDSLError(f"参数提取节点 {node.id}：{exc}") from exc
    elif node.type == "variable_assigner":
        if not data.get("target"):
            raise WorkflowDSLError(f"赋值节点 {node.id} 未指定目标全局变量")
        action = data.get("action", "overwrite")
        if action not in ("overwrite", "append", "clear"):
            raise WorkflowDSLError(f"赋值节点 {node.id} 的 action 只能为 overwrite/append/clear")
    elif node.type == "document_extractor":
        if not data.get("url"):
            raise WorkflowDSLError(f"文档提取节点 {node.id} 缺少 url 配置")
    elif node.type == "list_operator":
        if "input" not in data:
            raise WorkflowDSLError(f"列表操作节点 {node.id} 缺少 input 配置")
    elif node.type == "tool_call":
        source = str(data.get("source") or "").strip().lower()
        if source == "mcp":
            if not data.get("server_id"):
                raise WorkflowDSLError(f"能力调用节点 {node.id} 未选择 MCP 服务器")
            if not data.get("tool_id"):
                raise WorkflowDSLError(f"能力调用节点 {node.id} 未选择 MCP 工具")
        elif source == "skill":
            if not data.get("skill_id"):
                raise WorkflowDSLError(f"能力调用节点 {node.id} 未选择技能包")
            execution_mode = str(data.get("execution_mode") or "llm").strip().lower()
            if execution_mode not in ("llm", "script", "agent"):
                raise WorkflowDSLError(
                    f"能力调用节点 {node.id} 的技能执行方式只能为 llm/script/agent"
                )
            if execution_mode == "script" and not str(data.get("script_path") or "").strip():
                raise WorkflowDSLError(f"能力调用节点 {node.id} 未选择要执行的技能脚本")
            file_inputs = data.get("file_inputs")
            if file_inputs:
                if execution_mode not in ("script", "agent"):
                    raise WorkflowDSLError(
                        f"能力调用节点 {node.id} 的文件输入仅支持脚本执行或 Agent 执行"
                    )
                if not isinstance(file_inputs, list):
                    raise WorkflowDSLError(
                        f"能力调用节点 {node.id} 的 file_inputs 必须是 [{{name, value}}] 数组"
                    )
                names: set[str] = set()
                for item in file_inputs:
                    if not isinstance(item, dict):
                        raise WorkflowDSLError(
                            f"能力调用节点 {node.id} 的文件输入项必须是 {{name, value}} 对象"
                        )
                    file_name = str(item.get("name") or "").strip()
                    if not file_name or len(file_name) > 64 or any(
                        ord(ch) < 0x20 for ch in file_name
                    ):
                        raise WorkflowDSLError(
                            f"能力调用节点 {node.id} 的文件输入名称非法"
                        )
                    if file_name in names:
                        raise WorkflowDSLError(
                            f"能力调用节点 {node.id} 的文件输入名称重复：{file_name}"
                        )
                    names.add(file_name)
        elif source:
            raise WorkflowDSLError(f"能力调用节点 {node.id} 的来源只能为 mcp/skill")
        else:
            # 兼容历史配置：没有 source 时仍按 REST 工具调用校验
            url = str(data.get("url") or "").strip()
            if not url:
                raise WorkflowDSLError(f"工具节点 {node.id} 未配置 URL")
            method = str(data.get("method") or "GET").upper()
            if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                raise WorkflowDSLError(f"工具节点 {node.id} 非法的 Method：{method}")
    elif node.type == "answer":
        if "answer" not in data:
            raise WorkflowDSLError(f"回复节点 {node.id} 缺少 answer 模板配置")


def detect_cycle(graph: GraphSpec) -> Optional[list[str]]:
    """DFS 环检测，返回环路径（如 ['a','b','c','a']），无环返回 None。"""
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {nid: WHITE for nid in graph.nodes}
    parent: dict[str, Optional[str]] = {}

    def build_path(start: str, end: str) -> list[str]:
        # 沿 parent 链从 end 回溯到 start，返回 [start, ..., end]，再补上 end->start 的闭环
        chain: list[str] = []
        cur: Optional[str] = end
        while cur is not None and cur != start:
            chain.append(cur)
            cur = parent.get(cur)
        if cur is None:
            return [start, end]
        chain.append(start)
        cycle = list(reversed(chain))
        cycle.append(start)
        return cycle

    # 迭代式 DFS，避免深图递归爆栈
    for root in graph.nodes:
        if color[root] != WHITE:
            continue
        color[root] = GRAY
        parent[root] = None
        # 后继用 deque 而不是 list.pop(0)：后者每次都要把整个列表前移，出度大的
        # 节点（如分类节点接十几个分支）在这里会退化。
        stack: list[tuple[str, deque]] = [
            (root, deque(graph.next_nodes(root)))
        ]
        while stack:
            node_id, successors = stack[-1]
            if not successors:
                color[node_id] = BLACK
                stack.pop()
                continue
            nxt = successors.popleft()
            if color[nxt] == GRAY:
                return build_path(nxt, node_id)
            if color[nxt] == WHITE:
                color[nxt] = GRAY
                parent[nxt] = node_id
                stack.append((nxt, deque(graph.next_nodes(nxt))))
    return None


def topological_order(graph: GraphSpec) -> list[str]:
    """拓扑序（用于变量可见性计算），存在环时抛 WorkflowDSLError。"""
    order: list[str] = []
    indegree = {nid: len(graph.incoming(nid)) for nid in graph.nodes}
    # 队列必须用 deque.popleft()：list.pop(0) 每次 O(n)，整体退化到 O(n²)
    queue = deque(nid for nid, d in indegree.items() if d == 0)
    while queue:
        nid = queue.popleft()
        order.append(nid)
        for e in graph.outgoing(nid):
            indegree[e.target] -= 1
            if indegree[e.target] == 0:
                queue.append(e.target)
    if len(order) != len(graph.nodes):
        raise WorkflowDSLError("图中存在循环依赖，无法计算拓扑序")
    return order


# 各节点类型对外暴露的输出变量 schema（前端变量选择器使用）
def node_output_schema(node: NodeSpec) -> list[dict[str, str]]:
    """返回节点输出变量声明：[{name, type, description}]。"""
    t = node.type
    if t == "start":
        out = []
        for v in node.get("variables") or []:
            if isinstance(v, dict) and v.get("name"):
                out.append({"name": v["name"], "type": v.get("type", "string"), "description": v.get("description", "")})
        return out
    if t == "llm":
        return [
            {"name": "text", "type": "string", "description": "模型输出文本"},
            {"name": "model", "type": "string", "description": "实际使用的模型"},
            {"name": "finish_reason", "type": "string", "description": "结束原因"},
            {"name": "usage", "type": "object", "description": "Token 用量 {prompt_tokens, completion_tokens, total_tokens}"},
        ]
    if t == "code":
        out = []
        for v in node.get("outputs") or []:
            if isinstance(v, dict) and v.get("name"):
                out.append({"name": v["name"], "type": v.get("type", "string"), "description": v.get("description", "")})
        return out
    if t == "http_request":
        return [
            {"name": "status_code", "type": "number", "description": "HTTP 状态码"},
            {"name": "body", "type": "string", "description": "响应体原文"},
            {"name": "json", "type": "object", "description": "响应 JSON（可解析时）"},
            {"name": "headers", "type": "object", "description": "响应头"},
        ]
    if t == "variable_aggregator":
        return [{"name": "output", "type": "any", "description": "聚合命中的变量值"}]
    if t == "knowledge_retrieval":
        return [
            {"name": "results", "type": "object", "description": "命中列表 [{text, score, filename, ...}]"},
            {"name": "count", "type": "number", "description": "命中条数"},
            {"name": "context", "type": "string", "description": "拼接后的引用上下文文本"},
        ]
    if t == "template":
        return [{"name": "output", "type": "string", "description": "模板渲染结果"}]
    if t == "iteration":
        return [
            {"name": "results", "type": "object", "description": "每项子图输出组成的数组"},
            {"name": "count", "type": "number", "description": "迭代项数"},
            {"name": "error_count", "type": "number", "description": "失败项数（skip 策略下）"},
        ]
    if t == "question_classifier":
        return [
            {"name": "category", "type": "string", "description": "命中的分类名称"},
            {"name": "category_id", "type": "string", "description": "命中的分类 ID"},
        ]
    if t == "parameter_extractor":
        # 按 fields 平铺输出（每个字段一个可引用变量），与执行器实际写进
        # 黑板的输出键一致。此前这里返回字面量 "*"，前端变量选择器照单全收，
        # 插出的 {{#node.*#}} 运行时必然 VARIABLE_NOT_FOUND
        out = []
        for v in node.get("fields") or []:
            if isinstance(v, dict) and v.get("name"):
                item = {
                    "name": v["name"],
                    "type": v.get("type", "string"),
                    "description": v.get("description", ""),
                }
                if not v.get("required"):
                    # 可选字段在「原文没提到」时不会出现在输出里，引用它会得到
                    # VARIABLE_NOT_FOUND。变量选择器据此打「可能缺失」标记，
                    # 免得用户以为所有字段都一定拿得到（缺陷 D10）
                    item["may_be_missing"] = "true"
                out.append(item)
        return out
    if t == "variable_assigner":
        return [{"name": "value", "type": "any", "description": "赋值后的最新值"}]
    if t == "document_extractor":
        return [
            {"name": "text", "type": "string", "description": "提取的纯文本"},
            {"name": "char_count", "type": "number", "description": "文本长度"},
            {"name": "file_type", "type": "string", "description": "文件扩展名"},
        ]
    if t == "list_operator":
        return [
            {"name": "items", "type": "object", "description": "处理后的列表"},
            {"name": "count", "type": "number", "description": "条数"},
        ]
    if t == "tool_call":
        source = str(node.get("source") or "").strip().lower()
        if source in ("mcp", "skill"):
            return [
                {"name": "text", "type": "string", "description": "调用结果文本"},
                {"name": "structured", "type": "object", "description": "结构化结果（MCP structuredContent；技能为空）"},
                {"name": "raw", "type": "any", "description": "原始返回（MCP content；技能为 usage/finish_reason）"},
                {"name": "source", "type": "string", "description": "来源：mcp / skill"},
                {"name": "name", "type": "string", "description": "工具名或技能名"},
            ]
        return [
            {"name": "status_code", "type": "number", "description": "HTTP 状态码"},
            {"name": "data", "type": "any", "description": "按 response_key 提取的数据（未配置则为整个 JSON）"},
            {"name": "body", "type": "string", "description": "响应体原文"},
            {"name": "headers", "type": "object", "description": "响应头"},
        ]
    if t == "answer":
        return [{"name": "answer", "type": "string", "description": "回复文本"}]
    return []


def upstream_variables(graph: GraphSpec, node_id: str) -> list[dict[str, Any]]:
    """计算某节点的全部可见上游变量（沿拓扑序的祖先节点输出），供变量选择器使用。"""
    ancestors: dict[str, int] = {}

    def visit(cur: str, depth: int) -> None:
        for e in graph.incoming(cur):
            src = e.source
            # 分支未选中的来源也计入引用能力（与 Dify 一致：画布连线即可见）
            if src not in ancestors or ancestors[src] > depth:
                ancestors[src] = depth
                visit(src, depth + 1)

    visit(node_id, 0)
    result = []
    for src in sorted(ancestors, key=lambda n: (ancestors[n], n)):
        node = graph.node(src)
        result.append(
            {
                "node_id": src,
                "title": node.title,
                "type": node.type,
                "variables": node_output_schema(node),
            }
        )
    return result
