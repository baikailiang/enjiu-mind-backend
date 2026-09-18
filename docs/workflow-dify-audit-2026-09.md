# 对标 Dify 的工作流补全审计报告（Audit v1）

> 日期：2026-09-14
> 审计对象：`enjiu-mind-backend`（app/core/workflow_engine，v3.0）+ `enjiu-mind-frontend`（components/workflow）
> 对标基线：Dify 官方工作流（截至 2025-2026：Loop v1.2 / Agent 节点 / Trigger v1.10 / 错误处理三策略 / 结构化输出）
> 审计方法：全量代码走读（引擎 5,472 行 + 前端 4,864 行）× 官方节点语义逐项比对 × 测试基线实测

---

## 1. 现状盘点

### 1.1 已具备（17 类节点，前后端注册表对齐）

start / end / llm / code / http_request / if_else / variable_aggregator / template /
knowledge_retrieval / iteration / variable_assigner / question_classifier /
parameter_extractor / document_extractor / list_operator / tool_call / answer

引擎侧已达到生产基线的能力（相对 Dify 的**持平或超越项**）：

| 能力 | 现状 | 对标结论 |
|---|---|---|
| DAG 调度 | asyncio 并行（信号量 10）、分支激活、跳过传播、汇聚点只等激活路径 | ≈ Dify |
| 环检测 | 前后端各一份迭代式 DFS，拒绝环路入图 | ≈ Dify |
| 条件分支 | 多 Case 按序命中（ELIF 语义）、and/or、16 运算符、命中详情落 metadata | ≈ Dify |
| 迭代 | 嵌套子图、并发 1-10、单项超时、terminate/skip 策略、子图事件回流 | ≈ Dify（缺并行开关与事件族，见缺口） |
| 重试 | max_retries 0-5 + 指数退避 + 配置类错误不重试（白名单判定） | ≈ Dify |
| 超时 | 节点级 wait_for（默认 120s / 上限 600s），代码/HTTP/LLM/迭代各自独立上限 | ≈ Dify |
| 可观测性 | 20+ 错误码分类、排错建议、堆栈、节点级毫秒打点、step_logs、双表落库 | **超越 Dify**（Dify 无内置排错建议体系） |
| 多租户 | 自建租户体系、强制隔离、越权 404/403 有测试覆盖 | Dify 无对应（项目独有需求） |
| SSE | workflow.*/node.* + answer + node.log，心跳 15s | ≈ Dify |
| 版本管理 | 发布快照 + 版本历史 + 一键回滚 | ≈ Dify |

### 1.2 测试基线（实测）

- 后端：`pytest tests/workflow` → **141 通过 / 1 失败**（失败项见 §2 Bug-1）
- 前端：**无任何测试框架**（package.json 无 jest/vitest/@testing-library，无 test script）
- 环境备注：交付文档所写 `D:\miniconda\envs\enjiu-desktop` 不存在，实际可用环境为
  `C:\Users\w\.conda\envs\enjiu-mind\python.exe`（已实测可跑全套件）

---

## 2. 确认的 Bug（审计期间发现，P0 修复队列）

### Bug-1【P0】HTTP 节点丢弃 URL 自带查询串
- **现象**：`test_http_get_with_params` 失败。URL `http://mock.local/api?fixed=1` + params
  `{page: 2}` 实际请求 `http://mock.local/api?page=2`，`fixed=1` 被静默丢弃。
- **根因**：`app/core/workflow_engine/executors/http.py:75` 直接把 `params` 传给 httpx，
  httpx 语义是**整体替换** query string 而非合并。
- **修复方向**：解析 URL 已有 query，与 params 配置合并后再发（TDD：失败测试已在库中，
  修复后须全绿）。

### Bug-2【P1】`continue_on_error` 失败节点的下游引用必然连锁失败
- **根因**：`engine.py` 中 FAILED 来源被视为"激活入边"放行下游，但失败节点从未写入
  outputs（`engine.py:278` 仅成功路径 `pool.set_node_outputs`），下游对它的任何
  `{{#node.var#}}` 引用都会抛 `VARIABLE_NOT_FOUND` → 连锁失败，等价于没开容错。
- **修复方向**：失败节点向变量池写入空 outputs；配合缺口 §3-3 的 default_value 一起做。

### Bug-3【P2】代码节点声明 outputs 未做校验/类型强转
- `data.outputs` 仅用于变量选择器展示（`dsl.py:396`），实际输出原样透传
  （`code.py:_ensure_serializable`）。Dify 语义：按声明输出变量裁剪 + 类型强转，
  超出声明的输出被丢弃。参数传递异常场景下会放大故障面。

---

## 3. 与 Dify 的能力缺口（按优先级）

### P0 —— 正确性 / 生产阻断（先做，均需 TDD 先行）

| # | 缺口 | Dify 语义 | 本项目现状 |
|---|---|---|---|
| 1 | HTTP query 合并 Bug | URL 与 params 合并 | Bug-1，已有失败测试 |
| 2 | 错误处理三策略 | ① 默认值 default_value ② 错误分支 fail_branch（失败出边） ③ continue_on_error | 仅 ③，且 ③ 有 Bug-2 连锁失败问题；缺失败出边连线语义（`edge.source_handle` 需支持 `on-failed`） |
| 3 | 代码节点输出契约 | 声明 outputs 强制校验+类型强转 | Bug-3，仅展示 |
| 4 | `node.retry` / `node.exception` 事件族 | 重试/异常独立事件 | 重试只进了 step_logs，前端无法在时间轴上标记"重试中" |

### P1 —— 节点生态关键缺口（对标 Dify 2025 主线）

| # | 缺口 | Dify 语义 | 说明 |
|---|---|---|---|
| 5 | **Loop 循环节点** | v1.2 引入：do-while/while 语义、break 条件、loop 变量（跨轮读写）、循环体可视化画布 | 现仅有 iteration（遍历数组），无法表达"迭代直到满足条件"；Loop 与 iteration 是两个节点。复用 iteration 的子图机制，新增：循环变量池、break 条件求值器、最大轮数保护 |
| 6 | **LLM 结构化输出** | JSON Schema 声明 → 输出按 schema 校验/解析，前端可视化 Schema 编辑器 | 现仅自由文本；结构化输出 + Loop 变量是 Dify Deep-Research 场景的基石 |
| 7 | **LLM 对话记忆（memory）** | window size / role prefix，chatflow 多轮上下文注入 | 现无任何记忆机制；先做"注入上游文本窗口"的单轮版，chat 会话语义留 P3 |
| 8 | **全局变量前端编辑器** | Environment/Conversation Variables 面板 | 后端 `features.global_variables` 已支持（assigner 用），前端只能导出 DSL 手改（panels.tsx:657 明示此妥协） |
| 9 | **迭代节点增强** | 并行模式开关 + 并行数、异常输出"移除"策略、output_variable 指定、iteration_started/next/finished 事件 | 现有 terminate/skip；skip 时结果数组混入 `{"__error__":...}`，无"移除"选项 |
| 10 | **前端测试框架** | （TDD 约束要求） | Vitest + @testing-library/react，优先覆盖 dsl.ts（环检测/导入导出）、store.ts、dsl-vars.ts |

### P2 —— 能力补全 / 加固

| # | 缺口 | Dify 语义 | 说明 |
|---|---|---|---|
| 11 | Agent 节点 | LLM function-calling 循环 + 工具注册（2025 主线） | 先接 REST 工具（复用 tool_call 的鉴权/映射层）+ 循环决策执行器；MCP 留接口 |
| 12 | 知识检索增强 | 多知识库选择、rerank 模型、元数据过滤、引用 citation 输出 | 现单库、无 rerank |
| 13 | sys 变量体系 | `sys.query / sys.files / sys.workflow_run_id / sys.dialogue_count` 等 | 现仅 start 自定义变量；先注入运行级 sys.* 到变量池 `_sys` 命名空间 |
| 14 | 文件输入体系 | start 节点 file/file-list 类型 + 文件上传 API + document_extractor 接文件变量 | 现仅 URL 拉取 |
| 15 | 并发安全（多 worker） | 停止信号/运行注册表跨进程 | `_ACTIVE_RUNS` 为进程内注册表（runner.py:57），多 uvicorn worker 下 stop API 失效；改为 DB 停止标志 + 引擎轮询 |
| 16 | HTTP/工具节点细节 | SSL 校验开关、curl 导入、分项 connect/read/write 超时 | 现无 SSL 开关与 curl 导入 |
| 17 | 前端迭代子图可视化 | 循环体独立画布 | 现为 JSON 编辑器（panels.tsx IterationPanel），可用性差距最大项之一 |
| 18 | 变量聚合分组 | 高级聚合：按 group 分组取值、输出类型过滤 | 现单优先级列表 |

### P3 —— 平台级（远期）

| # | 缺口 | 说明 |
|---|---|---|
| 19 | Triggers（v1.10）：Webhook / Schedule / Plugin 触发器 | 需新增触发器表 + 调度器（Celery 已具备）+ webhook 入口 API |
| 20 | 工作流发布为工具（workflow-as-tool）/ 子工作流 | 跨工作流调用 |
| 21 | Chatflow 会话语义 | conversation variables、多轮 sys.query、对话窗口——平台尚无聊天应用形态 |
| 22 | 人工审批节点（human-in-the-loop） | 暂停-恢复运行状态机 |
| 23 | Dify DSL 互操作 | 导入 `kind: app` 格式（现有 envelope 为自有格式） |
| 24 | 代码沙箱容器化（gVisor/独立服务）、密钥资产租户级加密存储 | 文档 §9 已列边界 |

---

## 4. 实施顺序建议（下一步即开工）

```
批次 A（P0，1 个开发环）：Bug-1 修复 → Bug-2 容错语义 → Bug-3 输出契约 → fail_branch/default_value 策略 → node.retry 事件
批次 B（P1）：Loop 节点（后端执行器+校验+事件 → 前端节点/面板）→ LLM 结构化输出 → 全局变量 UI → 迭代增强 → Vitest 落地
批次 C（P2+）：Agent 节点 → 知识检索增强 → sys/files 体系 → 多 worker 加固
```

每批次遵循：先写 Pytest/Vitest（含环路、长耗时、参数异常场景）→ 实现 → 自愈循环至 100% →
输出《开发进度报告》（[已实现节点] / [修复的 Bug] / [测试通过率]）。

---

## 5. 审计依据（Dify 官方）

- Trigger（v1.10.0）：https://dify.ai/blog/introducing-trigger
- Agent 节点：https://docs.dify.ai/en/cloud/use-dify/nodes/agent
- Loop（v1.2.0）：https://www.linkedin.com/posts/langgenius_dify-workflow-loop-activity-7315991745433915392-wao6
- 知识检索节点：https://docs.dify.ai/en/cloud/use-dify/nodes/knowledge-retrieval
- Releases：https://github.com/langgenius/dify/releases
