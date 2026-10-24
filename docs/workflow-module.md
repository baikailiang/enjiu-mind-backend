# 可视化 AI 工作流模块 — 交付文档

> 版本：3.0.1（2026-10-21，LLM 节点真机测试修复 + 运行语义补充；3.0 为 2026-09-13 Dify 节点生态对齐）
> 定位：对标/超越 MaxKB 与 Dify 节点生态的**完全隔离**工作流模块，多租户、全链路诊断、生产可用。
> 红线遵守情况：**未修改任何既有业务逻辑 / API 行为 / 数据表结构 / 页面**；仅 5 处加行式挂载点（见 §7）。

---

## 0.1 v3.0 节点生态（Dify 对齐，17 类全部接入诊断体系）

| 节点 | 类型标识 | 关键能力 | 专属错误码 |
|---|---|---|---|
| 开始/结束 | start / end | 输入 Schema 校验、输出映射 | START_INPUT_INVALID |
| LLM | llm | 流式（仅 SSE 运行生效，见 §0.1.2 O1）、多厂商、密钥环境变量兜底、**图片输入（URL / 变量 → 最多 4 张）** | LLM_TIMEOUT / LLM_API_ERROR / LLM_CONFIG_ERROR / LLM_EMPTY_RESPONSE / IMAGE_FETCH_FAILED / IMAGE_TOO_LARGE / IMAGE_UNSUPPORTED_TYPE / MODEL_NO_VISION |
| 代码执行 | code | Python/JS 子进程沙箱、超时、日志回传 | PYTHON_SYNTAX_ERROR / CODE_RUNTIME_ERROR |
| HTTP 请求 | http_request | 变量插值、SSRF 防护、ignore_errors | HTTP_TIMEOUT / HTTP_UPSTREAM_ERROR / HTTP_CONNECTION_ERROR |
| 条件分支 | if_else | 多条件 and/or、16 运算符、多分支 handle | CONDITION_EVAL_FAILED |
| 变量聚合 | variable_aggregator | 优先级取值 + 字面量兜底 | AGGREGATOR_NO_MATCH |
| 模板转换 | template | Jinja2（StrictUndefined） | TEMPLATE_SYNTAX_ERROR / TEMPLATE_RENDER_ERROR |
| 知识库检索 | knowledge_retrieval | bge-m3+Milvus、阈值过滤、context 拼接 | KNOWLEDGE_BASE_NOT_FOUND / RETRIEVAL_ERROR |
| **迭代** | iteration | **嵌套子图**逐项执行、并发上限、单项超时、terminate/skip 策略、results 聚合；子图事件汇入父节点打点 | ITERATION_INPUT_NOT_LIST / ITERATION_TIMEOUT / SUBGRAPH_EXECUTION_FAILED |
| **变量赋值** | variable_assigner | 全局变量（features.global_variables）overwrite/append/clear，类型强转 | VARIABLE_ASSIGN_TARGET_NOT_DECLARED / VARIABLE_TYPE_MISMATCH |
| **问题分类** | question_classifier | LLM 意图分类，精确+模糊匹配，命名分支 handle（case-*+else） | CLASSIFICATION_PARSE_FAILED / NO_MATCHED_CATEGORY |
| **参数提取** | parameter_extractor | 字段 Schema、JSON 宽松解析、string/number/boolean/array 强转 | EXTRACTION_SCHEMA_MISMATCH / REQUIRED_PARAM_MISSING |
| **文档提取** | document_extractor | URL 下载（SSRF 防护/超时/50MB 上限）+ txt/md/markdown/csv/json/log 原生 + pdf/docx/pptx/xlsx 可插拔解析（docling 默认即支持后两者：pptx 按页导出标题与表格，xlsx 按工作表导出表格、公式取缓存值） | DOCUMENT_PARSE_ERROR / UNSUPPORTED_FILE_TYPE / FILE_DOWNLOAD_TIMEOUT |
| **列表操作** | list_operator | 过滤（16 运算符）/排序/切片/字段提取，纯配置零代码 | LIST_OPERATOR_INPUT_NOT_LIST |
| **工具调用** | tool_call | REST 工具框架：bearer/api_key 鉴权、变量映射、response_key 点路径提取 | TOOL_AUTH_FAILED / TOOL_TIMEOUT_ERROR / TOOL_RESPONSE_PARSE_ERROR |
| **直接回复** | answer | Chatflow 式中途流式推送（SSE answer 事件，打字机渲染到节点卡片与回答区） | ——（渲染节点） |

前端配套：8 个新节点卡片（图标/配色/摘要）、分类器与条件分支的**多分支动态插槽**、8 个专属配置面板
（含共享 LLM 配置块、迭代子图 JSON 编辑器、提取字段 Schema 编辑器、工具鉴权配置）、全部节点
接入 `/` 变量树、单节点试跑与深度诊断。Bug 修复：js-yaml v5 ESM 导入方式（YAML 导出运行时崩溃隐患）。

### 0.1.1 LLM 节点「吃图」（2026-10-21）

节点 `data` 新增两个可选字段，历史工作流与旧快照无需迁移（DSL 不拒绝未知字段）：

```jsonc
{ "images": ["{{#start.photo#}}", "https://cdn.example.com/a.png"],
  "image_detail": "auto" }   // auto（缺省，不显式下发）| low | high
```

执行链路（`app/core/workflow_engine/image_input.py` + `executors/llm.py`）：

1. **地址归一化**：变量解析后拍平嵌套数组、去空去重、最多 4 张（超出的丢弃并打 warn）；
2. **取值**：`data:` 直接解码，`http(s)` 后端下载（复用 HTTP 节点的 `_guard_private_host`
   逐跳 SSRF 校验 + 15s 超时）；**任何一张失败即整体失败**，避免少喂一张图却拿到看似正常的错结论；
3. **校验**：按魔数判定 png / jpeg / webp（不信扩展名，也不全信 Content-Type —— 图床常见
   `application/octet-stream`，防盗链会返回 `text/html` 登录页）；单张 ≤10MB、单次 ≤20MB；
4. **内联**：统一转成 base64 data URL 发给模型；`metadata` 只记 `{source, mime, bytes, origin}`，
   **不落 base64**（否则运行记录单行涨到几 MB）；
5. **协议**：带图时把 DashScope 原生端点（`.../api/v1`）自动改写成同域 `.../compatible-mode/v1`
   —— 原生分支只实现了 SDK 的文本方法，喂 content 数组会报与真实原因无关的 `url error`；
   火山 Responses 侧把 chat 的 `image_url` / `text` 映射成 `input_image` / `input_text`。

纯文本节点行为完全不变。两处保护：带图且 `max_tokens` < 512 时按 512 执行并打 warn（实测预算太小
会被思考过程吃光，现象是 200 + 空正文）；带图返回空正文直接抛 `LLM_EMPTY_RESPONSE`，不把空串交给下游。
`model_type` 只做**软提示**（选了「深度思考」模型却配了图片时面板给黄色提示），不做硬校验 ——
`model_type` 只是用途声明，实测有登记成 vlm 能识图的模型，也有登记成 llm 能识图的模型。

### 0.1.2 LLM 节点运行语义补充（2026-10-21 真机测试后补）

以下四条来自 admin 租户下的 30 例真机用例（真实模型、零 mock）。O1–O3 **不是缺陷**，而是
「设计如此 / 厂商语义如此，但容易被误读」的行为；O4 是真缺陷，已修。写在这里是为了让排障的人
少绕一圈 —— 尤其是 O2，看 `run.status` 永远发现不了它。

| 编号 | 行为 | 什么时候会踩到 | 怎么处理 |
|---|---|---|---|
| **O1** | 阻塞运行下 `stream` 开关**不生效** | 用 `POST /workflows/{id}/run` 调接口，指望逐字返回 | 要真流式只能走 `POST /workflows/{id}/run/stream`（SSE）；阻塞接口没有接收增量的通道 |
| **O2** | `continue_on_error` 放行后，整次运行仍显示**成功** | 定时任务里模型密钥过期、节点全 401 | 别信 `run.status`，看 `/runs/{run_id}/logs` 里每个节点的 `status` |
| **O3** | 思考型模型的 `max_tokens` **不是正文上限** | 按 `max_tokens` 估成本、或把它当字数限制 | 成本按 `total_tokens` 估；正文长度靠提示词约束，不靠 `max_tokens` |
| **O4** | 模型地址不通原先报 `HTTP_CONNECTION_ERROR` | `api_base` 域名/端口写错 | **已修**：现归 `LLM_API_ERROR`，文案带模型名与 `api_base` |

#### O1 · 阻塞运行不流式（设计使然，不需要改代码）

`engine.py` 把 `stream_enabled=self.stream` 传给执行器，而 `POST /run` 进来时 `self.stream=False`
（`runner.py` 的默认值），`chat_completion` 里 `want_stream = ctx.stream_enabled and ...`
第一个条件即为假。所以：

- 节点配置里的 `stream` 在阻塞运行下被**静默忽略**，`metadata.stream` 恒为 `false`；
- 同一提示词下 `stream=true` 与 `stream=false` 的正文**逐字一致**（实测均为「流式与非流式一致。」）；
- 想要逐字输出只有两条路：编辑器的 `POST /run/stream`（SSE，`node.delta` 推送增量），
  或 `answer` 节点 + 前端 `answer` 事件通道。

前端配置面板已在该开关下补了提示文案，避免用户以为「开了没反应是 bug」。

#### O2 · 容错放行是静默失败（排障时最容易误判的一条）

`engine.py` 只在**未开启**容错时才写 `run.error_code` 并中止；开了 `continue_on_error: true`
的节点失败后走 `pool.set_failed(node_id)`，把输出置为空 `{}`：

- 失败节点自身 `node_executions[].status = failed`、带 `error_code`（实测 401）；
- 但整图 `run.status = succeeded`、`run.error_code = None`；
- 下游引用它的输出时解析结果是 **`null`**（不是空串，也不是 `VARIABLE_NOT_FOUND`）。

实测（W17/W18）：llm_2 引用失败的 llm_1 输出 → 整图 `succeeded`、`answer = null`。
**所以「跑通了但输出是空的」这类报障，第一步永远是查运行日志的节点级状态，而不是看 run 状态。**

> 后续建议：`RunDetail` 增加 `failed_node_count`（从 `node_executions` 聚合即可，无需改表），
> 非 0 时前端标黄并触发告警。不要改 `run.status` 的枚举值（会破坏前端既有渲染）。

#### O3 · 思考型模型的 token 语义（厂商行为，只能靠文档和兜底）

`max_tokens` 限制的是**输出总预算**，思考过程（reasoning）也计入 `completion_tokens`，
而正文只是剩余部分：

| 场景 | 配置 | 实测 |
|---|---|---|
| 纯文本，预算偏小 | `max_tokens=8` | `completion_tokens=75`、正文仅 13 字、`finish_reason=length` |
| 带图，触发 512 下限 | `max_tokens=64` → 按 512 执行 | `completion_tokens=2944`、正文正常 |

两条实务结论：

1. **成本估算不能按 `max_tokens` 算**，要按运行记录里的 `total_tokens`（节点明细见
   `node_executions[].total_tokens`，输入/输出拆分看节点 `outputs.usage`）；
2. `max_tokens` 调得过小会出现「接口 200、正文空串」——比直接报错更难查。带图场景已由
   512 下限 + warn 兜住；纯文本场景目前仍可能拿到空正文，建议的加固是让
   `chat_completion` 对空正文一律抛 `LLM_EMPTY_RESPONSE`（当前只在带图时抛）。

---

## 0. v2.0 可观测性升级（对标 MaxKB 线上实例，只读勘测后实现）

以 MaxKB 生产实例（AIME 平台）画布为参照提炼的关键对齐项与超越项：

| MaxKB 规范 | 本系统实现 |
|---|---|
| 检索节点参数体系（检索模式 / top_n / 相似度阈值 / 最大引用字符数 / 输出到上下文开关） | `knowledge_retrieval` 节点：kb_id、query（变量引用）、top_k(1-20)、score_threshold、max_chars，输出 `results / count / context`（context 可直接喂 LLM 提示词） |
| 节点输出字段声明（开始/检索/代码节点均展示输出字段） | 前后端共享输出 schema（变量选择器数据源），画布卡片展示摘要 |
| 未配置态提示 | 画布卡片「未配置」琥珀徽标（按节点类型最小配置启发式判定） |
| 提示词内 `/` 唤起变量选择树 | 多行变量输入框按 `/` 直接唤起上游变量树（{x} 按钮同样可用） |
| 节点内联编辑 + 引用变量芯片 | 保留右侧配置抽屉（Dify 式），变量以 `{{#node.var#}}` 文本引用 + 选择树插入 |
| 调试模式 | **超越**：试运行实时推送节点级打点日志（SSE `node.log`），失败自动定位诊断 Tab |
| ——（MaxKB 仅展示错误消息） | **超越**：20 类错误码分类体系 + 排错建议 + 完整堆栈 + 节点内毫秒打点 + 重试计数 + 失败节点变量池快照 |

### 错误分类体系（`app/core/workflow_engine/errors.py`）

`VARIABLE_NOT_FOUND / NODE_TIMEOUT / HTTP_TIMEOUT / LLM_TIMEOUT / HTTP_CONNECTION_ERROR / HTTP_UPSTREAM_ERROR /
HTTP_INVALID_REQUEST / LLM_API_ERROR / LLM_EMPTY_RESPONSE / LLM_CONFIG_ERROR / PYTHON_SYNTAX_ERROR /
CODE_RUNTIME_ERROR / CODE_OUTPUT_ERROR / CONDITION_EVAL_FAILED / AGGREGATOR_NO_MATCH /
TEMPLATE_RENDER_ERROR / KNOWLEDGE_BASE_NOT_FOUND / RETRIEVAL_ERROR / START_INPUT_INVALID / INTERNAL_ERROR`

> **LLM 节点与 HTTP 节点共用异常类型、不共用错误码**：模型类节点（`llm` /
> `parameter_extractor` / `question_classifier`）的超时归 `LLM_TIMEOUT`、连不上归
> `LLM_API_ERROR`，文案里带模型名与 `api_base`；同一类异常在 `http_request` 节点上仍是
> `HTTP_TIMEOUT` / `HTTP_CONNECTION_ERROR`。这样用户不会因为看到「HTTP」字样去排查
> 根本不存在的 HTTP 节点（2026-10-21 真机测试 O4）。

每个失败节点产生 `ErrorInfo{code, message, suggestion, detail, stack_trace}`，随 SSE `node.completed`
事件推送（前端诊断 Tab 展示），并持久化到 `wf_node_execution_logs`。

### 重试机制

节点配置 `max_retries`（0-5，默认 0）对 `http_request / llm / code` 等瞬时类错误生效；
配置类错误（变量缺失/语法错误/参数非法）**不重试**、立即失败。`retry_count` 计入诊断表与 UI。

### 新表：`wf_node_execution_logs`（迁移 0018）

节点级执行明细与排错日志（每节点尝试一行）：入参/出参快照、error_type、error_message、
stack_trace、error_suggestion、error_detail、execution_time_ms、prompt/completion/total_tokens、
retry_count、step_logs（节点内打点 JSON）、started/finished_at。与紧凑状态表 `wf_node_executions`
同事务双写（前者供深度排错，后者供运行详情 API）。`wf_workflow_runs` 新增 `error_node_id / error_code`。

### 新 API

`GET /api/v1/workflows/{id}/runs/{run_id}/logs` —— 运行级节点诊断日志（租户强隔离，越权 404）。

### 前端调试面板 v2

- **时间轴视图**：按执行顺序排列节点（绿/红/灰/琥珀 + 耗时 + 重试次数 + 错误码芯片），点击行打开详情抽屉；
- **节点详情抽屉**：【输入参数】【输出结果】【排错诊断】三 Tab（失败自动定位诊断 Tab），
  JSON 树渲染、排错建议高亮、节点内打点时间线、原始堆栈折叠面板；
- **实时日志控制台**：`node.log` 事件经 150ms 批量缓冲写入（500+ 条/秒不卡顿、不丢日志，自动滚动）；
- `node.completed` 载海新增 attempt/retry_count/error_code/error_suggestion/error_detail/stack_trace/step_logs。

---

## 1. 架构总览

```
┌─ 前端 (Next.js 14 App Router) ──────────────────────────────┐
│ /workflows            工作流列表（卡片 + 新建/删除/搜索）      │
│ /workflows/[id]       全屏编辑器（ReactFlow 画布）            │
│   components/workflow/*  画布/节点/抽屉/调试面板/DSL/SSE      │
└──────────────┬───────────────────────────────────────────────┘
               │ REST + SSE（fetch 流式解析，无额外依赖）
┌──────────────▼───────────────────────────────────────────────┐
│ 后端 (FastAPI + SQLAlchemy 2.0 同步栈 + MySQL)                │
│ app/api/v1/endpoints/workflows.py   多租户 REST + SSE 端点    │
│ app/services/workflow_service.py    租户上下文 + CRUD + DSL    │
│ app/core/workflow_engine/                                     │
│   ├── dsl.py        图解析/校验/环检测/拓扑序/变量可见性        │
│   ├── variables.py  变量池 {{#node.var#}} 深度解析             │
│   ├── engine.py     asyncio DAG 调度器（并行/分支/跳过传播）   │
│   ├── events.py     SSE 事件契约                               │
│   ├── runner.py     运行编排：持久化 + 事件分发 + 单节点试跑   │
│   └── executors/    start/end/llm/code/http/if_else/聚合/模板  │
└───────────────────────────────────────────────────────────────┘
```

**执行链路**：编辑器保存草图（JSON DSL）→ 试运行走 `draft` 图 / API 调用走 `published` 快照 → `runner` 落 `wf_workflow_runs` 行并启动 `GraphEngine` → 节点级生命周期事件同时推送 SSE 与落库 `wf_node_executions` → 客户端断开自动 `stop()`，运行以 `stopped` 落库。

## 2. 数据表（前缀 `wf_`，全部带 tenant_id + 以 tenant_id 为首列的索引）

| 表 | 用途 | 关键字段 |
|---|---|---|
| `wf_tenants` | 租户 | code（全局唯一）、name、created_by |
| `wf_tenant_members` | 用户↔租户绑定 | (tenant_id, user_id) 唯一、role=owner/admin/member |
| `wf_workflows` | 定义（草稿+发布快照） | graph_dsl、published_graph_dsl、version、is_published |
| `wf_workflow_versions` | 发布版本历史（回滚用） | (workflow_id, version) 唯一、graph_dsl、note |
| `wf_workflow_runs` | 运行记录 | status/inputs/outputs/elapsed_time/total_tokens/source/trigger |
| `wf_node_executions` | 节点级执行快照 | node_id/status/inputs/outputs/error/耗时/Token/execution_metadata |

迁移文件：`alembic/versions/0017_workflow_engine.py`（带 `_table_exists` 幂等保护）。
已应用到本机 MySQL：`alembic stamp 0016_kb_embedding_model && alembic upgrade head`（该库历史上由 `create_all` 初始化、无 alembic_version，故需先 stamp——部署其他环境时若已有版本记录则直接 `upgrade head`）。

## 3. 多租户隔离设计

项目原有体系**没有租户概念**且 users 表不可改动，因此租户体系在新模块内自建：

- **自动开通**：用户首次访问工作流 API 时自动创建个人租户（`ws-{uid}-{username}`）并绑定为 owner；
- **切换**：请求头 `X-Tenant-Id` 可在本人所属租户间切换；非成员访问该租户 → **403**；
- **强隔离**：所有查询由 `workflow_service` 统一追加 `tenant_id` 过滤；跨租户访问资源一律 **404**（不暴露存在性）；
- **角色**：member 可编辑/运行/发布/导出；owner/admin 才能管理成员与删除工作流；
- 已有集成测试覆盖：越权读写 404、伪造 X-Tenant-Id 403、成员共享后可见、回退默认租户后不可见。

## 4. 图 DSL 规范

存储为 JSON（`graph_dsl`），导出可包裹为 YAML/JSON 信封：

```yaml
kind: enjiu-workflow
version: "1.0"
app: { name: ..., description: ..., icon: ... }
workflow:
  version: "1.0"
  nodes:
    - { id: start_1, type: start, title: 开始, position: {x: 0, y: 0},
        data: { variables: [{ name: query, type: string, required: true }] } }
  edges:
    - { id: e1, source: start_1, target: llm_1, sourceHandle: null }
```

- 节点类型（8 种，前后端注册表对齐）：`start / end / llm / code / http_request / if_else / variable_aggregator / template`
- 变量引用：`{{#node_id.var.path#}}`（深度取值、列表数字索引、精确引用保类型、内联混排转字符串）
- `sourceHandle` 仅 `if_else` 使用：`case-<case_id>` / `else`
- 校验规则（前后端各实现一份，后端权威）：唯一 start、ID 合法唯一、边引用存在、方向约束（start 不可为目标 / end 不可为源）、handle 合法性、DFS 环检测

### 节点执行语义

| 节点 | 要点 |
|---|---|
| start | 校验运行输入（必填/类型宽转换/默认值），输出即输入 |
| llm | OpenAI 兼容协议；provider 兜底 `VLM_{厂商}_API_KEY/MODEL/API_BASE` 环境变量；支持流式（token 增量经 `node.delta` 事件推送）——**仅在 `/run/stream` 下生效**，阻塞 `/run` 会强制关流（§0.1.2 O1） |
| code | **OS 子进程沙箱**（Python `-I` 隔离模式 / Node.js），stdin/stdout JSON 协议，超时强杀，print 收集为日志；约定 `main(variables) -> dict` |
| http_request | method/url/headers/params/body 全变量插值；**SSRF 防护**（默认禁私网/环回地址，`URL_ALLOW_PRIVATE_HOSTS=true` 放开，与项目爬虫约定一致）；响应 10MB 截断 |
| if_else | 多条件按序求值（and/or，16 种运算符），命中即走对应分支，未命中走 else |
| variable_aggregator | 候选变量按优先级取第一个非空，容忍缺失（可配字面量兜底） |
| template | Jinja2（StrictUndefined），变量以 `{name, value}` 注入 |
| end | 输出映射（引用/字面量），多 end 节点输出合并 |

**调度语义**：并行分支并发执行（信号量默认 10）；节点就绪 = 全部激活入边的来源已终结；分支未命中/上游被跳过 → 下游 SKIPPED 传播；汇聚点只等待激活路径；节点失败默认中止整图（`continue_on_error: true` 可放行）；单节点超时默认 120s（可配，上限 600s）。

**失败节点的两种终局**（排障必读）：

| 节点配置 | 节点状态 | 整图 `run.status` | `run.error_code` | 下游拿到的值 |
|---|---|---|---|---|
| 默认（`continue_on_error: false`） | failed | failed | 有，即该节点错误码 | ——（已中止） |
| `continue_on_error: true` | failed | **succeeded** | **null** | **`null`** |

第二行是 O2 的「静默失败」：整图看起来全绿，实际有节点挂着错误跑完了。判定方法是读
`GET /workflows/{id}/runs/{run_id}/logs` 里的节点级 `status` / `error_code`，不要只看运行状态。

## 5. API 清单（前缀 `/api/v1/workflows`，全部需 Bearer Token）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/workflows` | 列表（keyword/page/page_size） |
| POST | `/workflows` | 创建（可带 graph_dsl，创建即校验） |
| GET/PATCH/DELETE | `/workflows/{id}` | 详情（含草稿图）/ 保存草稿 / 删除（需 admin+） |
| POST | `/workflows/{id}/publish` | 发布草图为新版本（发布前强校验） |
| GET | `/workflows/{id}/versions` | 版本历史 |
| POST | `/workflows/{id}/versions/{v}/rollback` | 回滚到指定版本（覆盖草稿） |
| GET | `/workflows/{id}/export?format=yaml\|json` | 导出 DSL |
| POST | `/workflows/import` | 导入 DSL（YAML/JSON 自动识别，`name` 可覆盖名称） |
| GET | `/workflows/{id}/nodes/{node_id}/upstream-vars` | 节点可见上游变量（变量选择器数据源） |
| POST | `/workflows/{id}/run` | 阻塞运行 `{inputs, source: draft\|published}`，返回运行详情+节点快照。**一次拿完整结果，不支持流式**：节点 `stream` 在此路径上被忽略 |
| POST | `/workflows/{id}/run/stream` | **SSE 流式运行**（编辑器调试用，draft） |
| GET | `/workflows/{id}/run/stream?inputs={json}` | SSE GET 形式（EventSource 兼容） |
| GET | `/workflows/{id}/runs`、`/runs/{run_id}` | 运行记录列表 / 详情 |
| POST | `/workflows/{id}/runs/{run_id}/stop` | 停止进行中的运行 |
| POST | `/workflows/nodes/test` | 单节点沙箱试跑（不落库；`inputs.pool` 可注入上游变量池） |
| GET/POST/DELETE | `/workflows/tenant/current` `/tenant/members` … | 租户信息与成员管理 |

**SSE 事件契约**：`workflow.started / node.started / node.delta / node.completed / workflow.completed / workflow.failed / workflow.stopped`，15s 心跳（`: ping`）。`node.completed` 携带 `status(succeeded/failed/skipped)/elapsed_time/tokens/inputs/outputs/error/execution_metadata`。

## 6. 前端使用指南

- 入口：侧边栏「AI 工作台 → 工作流」；页面 `/workflows`（列表）、`/workflows/{id}`（全屏编辑器）。
- 编辑器：左栏节点面板（**拖拽或点击**添加）；画布支持框选、网格吸附、Minimap、缩放；右侧配置抽屉（点节点/双击打开）；底部调试面板。
- 快捷键：`Ctrl+Z / Ctrl+Shift+Z` 撤销重做，`Ctrl+C/V` 复制粘贴，`Delete/Backspace` 删除选中，`Ctrl+S` 保存，`Ctrl+Enter` 试运行。
- 变量引用：配置面板中所有带 `{x}` 图标的输入框，点击弹出上游变量树（按连线祖先自动计算），选中插入 `{{#node.var#}}`。
- 试运行：必填输入弹窗 → SSE 实时高亮（琥珀=运行中/绿=成功/红=失败/灰=跳过）→ 调试面板展示每节点输入/输出/日志/LLM 流式文本；再次点击「停止」可中止。
- 生命周期：自动保存（1.2s 防抖）→ 发布（生成版本）→ 版本历史一键回滚 → DSL 导入导出（文件或粘贴）。
- LLM 节点密钥：优先节点内 `api_key`，否则读服务端 `VLM_{厂商}_API_KEY`（与项目现有 `vlm_client` 同一套环境变量，零重复配置）。

## 7. 对既有文件的挂载点（全部为加行，零逻辑改动）

| 文件 | 改动 |
|---|---|
| `app/api/v1/router.py` | +2 行（import + include_router） |
| `app/models/base.py` | +7 行（wf_ 模型注册，供 alembic 发现） |
| `requirements.txt` | +4 行（pyyaml==6.0.3、jinja2==3.1.6 显式锁定） |
| `lib/api.ts`（前端） | 文件末尾追加工作流 API 区块（不改既有函数） |
| `components/layout/sidebar.tsx`（前端） | +1 个导航项（lucide `Workflow` 图标） |

数据库：仅新增 `wf_*` 六表（迁移 0017），未动任何既有表。

## 8. 测试与验证结论

| 层 | 覆盖 | 结果 |
|---|---|---|
| 引擎单元测试 | DSL 校验/环检测 17 例、变量池 9 例、执行器 20 例（Python/JS 真实子进程、LLM/HTTP MockTransport、SSRF、超时）、调度语义 16 例（线性/并行/分支跳过/失败中止/continue_on_error/多 end/流式 delta） | **62/62 通过** |
| API 集成测试 | SQLite 内存库 + 依赖覆写：CRUD/发布回滚/阻塞运行/SSE 两种方式/单节点试跑/导入导出回环/上游变量 | **24/24 通过** |
| 多租户隔离 | 自动开通、越权 404、伪造头 403、成员共享与权限边界、运行记录隔离 | **6/6 通过** |
| 回归 | 既有测试套件 | **51/51 通过（合计 137/137）** |
| 前端门禁 | `tsc --noEmit` + `next lint` + `next build` | 全部零错误，编辑器路由 117/195 kB |
| 线上 E2E | 真实 HTTP：分支路由/跳过传播/SSE 双通道/变量池单节点试跑/导入导出/快照落库 | 全部 PASS |
| 浏览器 E2E | 真实 Chrome：登录→建流→加节点→拖拽连线→删边→抽屉配置变量引用→SSE 试运行（成功 297ms，三节点绿色高亮+调试面板快照）→发布 v1→删除 | 全链路 PASS（附截图） |
| LLM 节点真机测试（2026-10-21） | 真实后端 + 真实厂商 API，零 mock，admin 租户下 30 个工作流：主链路 / 变量注入 / 生成参数 / 流式双通道 / 配置解析与失败路径 / 多节点与容错 / 视觉输入 | 27 例 23 PASS / 4 FAIL → 4 项已修复并真机复验通过（W1B / W7 / W23 / W5B），另补 21 条回归用例 |

## 9. 已知边界与后续建议

1. **代码节点沙箱边界** = OS 进程隔离 + 超时强杀（无网络/文件系统白名单）。如需更强隔离，建议后续替换为容器池（如 gVisor/firecracker 或独立 sandbox 服务）。
2. **LLM 节点密钥**不建议长期存在 DSL 中（会随导出带出）；推荐用环境变量方式。后续可加"密钥资产"表做租户级加密存储。
3. 运行记录暂无分页外的清理策略，建议后续加租户级保留期任务（Celery 已具备）。
4. SSE 断线当前语义为**停止运行**（stopped 落库）；如需断线续看，可基于 `run_id` + `GET /runs/{id}` 轮询补偿。
5. 前端变量选择器基于画布连线实时计算；后端 `/upstream-vars` 接口保留作为权威校验/外部集成用。
6. **阻塞 `/run` 不流式**（§0.1.2 O1）：节点 `stream` 开关只对 SSE 运行生效。若要把工作流当
   同步 API 用、又需要逐字返回，只能让调用方改走 `/run/stream`。
7. **容错放行会掩盖失败**（§0.1.2 O2）：`continue_on_error: true` 时整图 `succeeded`、
   `run.error_code = null`，失败只体现在节点级记录里。告警/巡检请以节点级状态为准；
   建议后续在 `RunDetail` 补 `failed_node_count` 聚合字段（只读聚合，不改表）。
8. **思考型模型的 `max_tokens` ≠ 正文上限**（§0.1.2 O3）：reasoning token 计入
   `completion_tokens`。成本按 `total_tokens` 估；`max_tokens` 过小可能出现「200 + 空正文」，
   带图场景已兜（512 下限 + `LLM_EMPTY_RESPONSE`），纯文本场景尚未兜底。

## 10. 快速上手

```bash
# 后端（环境 D:\miniconda\envs\enjiu-desktop）
cd D:\python_workspace\enjiu-mind-backend
D:\miniconda\envs\enjiu-desktop\python.exe -m alembic upgrade head   # 建 wf_ 表
D:\miniconda\envs\enjiu-desktop\python.exe -m uvicorn app.main:app --port 8000
D:\miniconda\envs\enjiu-desktop\python.exe -m pytest tests/ -q       # 137 用例

# 前端
cd D:\react_workspace\enjiu-mind-frontend
npm run dev            # http://localhost:4000/workflows
npm run build          # 生产构建门禁
```
