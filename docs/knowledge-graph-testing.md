# 知识图谱测试指南

> 面向：要在本机验证「文档知识图谱」和「全局洞察图谱」是否正常工作  
> 前置：后端已启动、MySQL 有数据、模型中心配好一个 LLM

---

## 〇、先看你当前的环境状态（2026-09-29 实测）

| 项                            | 状态                                | 说明                                           |
| ---------------------------- | --------------------------------- | -------------------------------------------- |
| `NEO4J_URI`                  | ✅ 已配 `bolt://106.75.245.188:7687` | **远程** Neo4j，TCP 端口实测**可连接**                 |
| 图存储                         | ✅ 只有 Neo4j（2026-10-12 起）           | 假存储已整体删除；连不上直接抛错，不再降级                        |
| 现有任务的 `enable_kg`            | ❌ **都没勾**                         | 知识图谱**从未被触发过**                               |

**结论**：你从来没跑过知识图谱。下面从零开始。

---

## 一、第 0 步：确认图存储通不通

**这一步必须先做** —— 图库连不上时相关任务会直接失败（不再降级到本地假存储），  
但失败是记在日志与任务结果里的，不先看一眼容易白测一轮。

```bash
curl -H "Authorization: Bearer <你的token>" \
  http://127.0.0.1:8000/api/v1/kgraph/health
```

> 这个接口是**平台级**的：概念向量全平台共享一份，因此和 `/kgraph/ontology/seed`
> 一样只对**平台超级管理员**开放，组织管理员 token 调用返回 `403 需要超级管理员权限`。

返回里看 **`driver`** 字段：

- `neo4j` + `ok: true` → ✅ 走真库
- `unavailable` + `ok: false` → ❌ 图库连不上，看 `degraded_reason` 找原因（URI / 账号 / 网络）

**顺便看 `vector_check` 这一段**（概念向量自检，2026-10-13 起）：

```json
"vector_check": {"status": "ok", "checked": 5, "min_cosine": 1.0,
                 "avg_cosine": 1.0, "model": "bge-m3",
                 "worst_concept": "PLC控制技术", "detail": "存量概念向量与当前向量服务同源，正常"}
```

| `status`      | 含义                                        | 怎么办                                     |
| ------------- | ----------------------------------------- | --------------------------------------- |
| `ok`          | 存量概念向量就是当前向量服务算的（余弦 ≥ 0.95）               | 不用管                                     |
| `stale`       | **换过向量模型/服务地址但没重算** —— 对齐正在产生噪声            | 跑 `/ontology/seed` 带 `{"force": true}`   |
| `empty`       | 图里没有带向量的概念                                | 跑 `/ontology/seed`                       |
| `unavailable` | 图库或向量服务不可用（此时对齐已降级为精确名称匹配）                | 先修服务；日志有「对齐 embedding 不可用」               |

它要防的是**静默失效**：换了本地向量模型后，存量概念向量与查询向量不再同源，但维度都是
1024 —— 接口全 200、没有任何异常，只是 `aligned` 暴跌。这是唯一能一眼看出来的地方。
（结果缓存 5 分钟，异常态 1 分钟；`?refresh=true` 强制重跑。）

> **不想敲 curl 的话**：前端「设置 → 平台运营」（仅平台超管可见）有同名卡片
> 「知识图谱 · 概念向量」，直接把上面这段摊开显示 —— 含状态、最低/平均余弦、抽样条数、
> 向量模型，`stale` 时给出该跑的 `force` 重算命令，并带「重跑体检」按钮（= `?refresh=true`）。

> 也可以直接开 `http://127.0.0.1:8000/docs` 用 Swagger UI 点，比 curl 方便。

---

## 二、微观图谱（文档知识图谱）测试

### 步骤 1：导入静态本体 ⚠️ **最关键，最容易漏**

**不导这个，后面的「对齐」全部落空** —— 没有标准概念可比，  
所有知识点都只会得到空的 `AlignmentResult`。

```bash
curl -X POST -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{"force": false}' \
  http://127.0.0.1:8000/api/v1/kgraph/ontology/seed
```

**验证**：

```bash
curl -H "Authorization: Bearer <token>" \
  http://127.0.0.1:8000/api/v1/kgraph/ontology
```

应该能看到 `IndustryStandard` / `JobRole` / `RequiredSkill` / `IndustrySkillConcept`  
四类都有数据（来自 `seed_data.py` 的人社部 / 教育部 1+X 真实标准）。

> `force: true` 会**重算概念 embedding** —— **换了向量模型（或改了 `LOCAL_EMBEDDING_API_BASE`）
> 时必须跑一次**，平时别开。
>
> 概念向量与对齐查询向量都固定用本地 bge-m3，而概念向量是写进图谱后长期不重算的存量数据。
> 换了本地向量服务后，存量概念向量还是旧模型算的、查询向量已是新模型算的 —— **维度都是 1024，
> 所以不报错**，只是相似度静默变成噪声、`aligned` 暴跌。
> **不用靠人记得去查**：`/kgraph/health` 的 `vector_check` 会直接告诉你（见第一节），
> `status: "stale"` 就是要重算。完整步骤见
> `knowledge-graph-construction.md` 第八节「运维步骤：换向量模型 / 换本地向量服务地址后的重算」。

### 步骤 2：导入一份**课程类**文档并勾选知识图谱

**文档类型很重要**：抽取 prompt 是**产教融合专用**的，认的是  
**培养方案 / 课程大纲 / 实训指导书**。拿一份「微信聊天记录导出指南」去测，  
抽出来必然是空的 —— 不是 bug，是文档不对口。

**推荐测试数据**（任选）：

- 某专业的**人才培养方案**（含课程列表、学分、先修关系）
- 某门课的**课程大纲**（含知识点列表、实训项目）
- **实训指导书**（含工具、软件、版本）

**操作**：导入向导 → 解析策略步骤 → 打开「构建知识图谱」→ 完成导入。

> 图谱是**导入流水线的最后一步**（进度 92%），是**异步**的 ——  
> 导入任务显示「已完成」之后图谱才刚跑完，刷新任务详情看。

### 步骤 3：验证抽取结果

**方式 A —— 看任务详情（推荐）**

任务列表 → 点该任务的「详情」→ 应该有一节「知识图谱」，  
显示**抽取摘要 + 可视化预览入口**。

**方式 B —— 查数据库**

```sql
SELECT JSON_EXTRACT(result_json, '$.kg') AS kg
FROM knowledge_import_tasks WHERE task_id = '<任务id>';
```

期望看到：

```json
{
  "status": "built",
  "node_count": 23,
  "edge_count": 31,
  "aligned": 8,
  "model": "glm-5.3",
  "store": "neo4j"
}
```

**怎么判断好坏**：

| 字段           | 说明                                             |
| ------------ | ---------------------------------------------- |
| `status`     | `built` = 成功；`failed` = 看 `error` 字段           |
| `node_count` | **0 就说明抽取失败了**（可能文档不对口，或模型没按要求输出 JSON）         |
| `aligned`    | **0 或异常偏低说明对齐没命中** —— 按顺序查：① 没导静态本体（回到步骤 1）；② 换过向量模型/服务地址但没重算概念向量（`force: true`）；③ 本地 bge-m3 服务不可用（降级成精确名称匹配，日志有 `对齐 embedding 不可用`）；④ 阈值 `0.70` 确实不合适 |
| `store`      | 恒为 `neo4j`（只有这一种实现）                             |

### 步骤 4：跑技能差距分析

```bash
curl -X POST -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{
    "question": "这个专业的学生距离岗位要求还差哪些技能？",
    "target_job_role": "网络安全工程师",
    "course_names": ["网络安全技术基础"]
  }' \
  http://127.0.0.1:8000/api/v1/kgraph/reasoning/gap-analysis
```

**注意 `student_no` 这个参数**：它对应图里的 `Student` 节点，  
但**全项目没有写入学生数据的地方**（见 `knowledge-graph-construction.md` 第四节）。  
所以：

- **不传** → 走「岗位要求 vs 知识库覆盖」，这是**目前唯一有意义的用法**
- **传了** → 那几段证据仍然是空（`OPTIONAL MATCH` 不会报错，但也没数据）

**别把「学生能力」当成能测的功能** —— 它还没实现。

---

## 三、宏观图谱（全局洞察图谱）测试

### ⚠️ 先知道一件事：它**没有自动喂数据的链路**

`POST /global-kgraph/build` 的请求体里要**你自己传 `texts`** ——  
它不会自动从知识库里捞内容。所以测试时你得手动准备文本。

**这既是限制也是方便**：不用真导入文档，几段文字就能测通整条链路。

### 步骤 1：全量构建（冷启动）

```bash
curl -X POST -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{
    "texts": [
      "网络安全工程师需要掌握防火墙配置、入侵检测、漏洞扫描与渗透测试",
      "数据标注员需要掌握图像标注规范、标注工具使用、质量抽检流程",
      "工业机器人运维需要掌握示教编程、故障诊断、PLC 基础",
      "网络安全应急响应需要掌握日志分析、取证流程、应急预案编写",
      "大数据运维需要掌握 Hadoop 集群部署、Spark 调优、监控告警"
    ]
  }' \
  http://127.0.0.1:8000/api/v1/global-kgraph/build
```

**文本条数建议 ≥ 20 条**，否则聚类没有意义（簇数会比文本数还多）。  
`GLOBAL_KGRAPH_NUM_CLUSTERS` 默认 60，小数据量下会自动收敛到实际能分的簇数。

**做了什么**：去噪 → L2 归一化 → MiniBatchKMeans 流式聚类 →  
写 `KnowledgeCluster` → 簇摘要 → 3 级层次社区报告。

### 步骤 2：看状态和社区报告

```bash
# 工作区与图库状态
curl -H "Authorization: Bearer <token>" http://127.0.0.1:8000/api/v1/global-kgraph/status

# 层次社区报告（level 1/2/3）
curl -H "Authorization: Bearer <token>" \
  "http://127.0.0.1:8000/api/v1/global-kgraph/communities?level=1"
```

**期望**：`communities` 返回若干条社区报告，每条有一段 LLM 生成的摘要，  
描述这一簇讲的是什么主题。

### 步骤 3：测「新型技能脱节预警」（这套引擎最有价值的功能）

**原理**：新内容如果对不上任何已有簇（相似度 < 0.85），说明出现了  
**教学体系还没覆盖的新技能方向**，会单列成预警。

```bash
curl -X POST -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{
    "texts": [
      "生成式人工智能应用工程师需要掌握大模型微调、提示词工程、RAG 检索增强",
      "AI 安全对齐工程师需要掌握红队测试、越狱防护、模型行为评估"
    ],
    "source_name": "2026 年新增岗位调研"
  }' \
  http://127.0.0.1:8000/api/v1/global-kgraph/ingest
```

**然后查预警**：

```bash
curl -H "Authorization: Bearer <token>" http://127.0.0.1:8000/api/v1/global-kgraph/alerts
```

**测什么**：上面两段是**故意选的「新方向」**（AI 相关，和之前的网络安全/数据标注  
不沾边）—— 期望它们**不被归入已有簇**，而是开新簇 + 出现在 `alerts` 里。

**再补一组对照组**（和已有内容相近的），应该被**归入已有簇**、**不产生预警**：

```bash
-d '{"texts": ["防火墙策略配置与入侵检测规则调优"], "source_name": "对照测试"}'
```

### 步骤 4：宏观战略问答

```bash
curl -X POST -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{"question": "从全校知识布局看，哪些技能方向存在教学缺口？", "top_communities": 10}' \
  http://127.0.0.1:8000/api/v1/global-kgraph/reasoning/macro-analysis
```

**Map-Reduce**：并行加载社区报告（Map）→ LLM 综合诊断（Reduce）。  
`top_communities` 控制喂给模型多少条报告（1~30）。

---

## 四、判断「测通了」的标准

**微观图谱** ✅：

- [ ] `/kgraph/health` 返回 `driver: neo4j`
- [ ] `/kgraph/health` 的 `vector_check.status` 是 `ok`（不是 `stale` / `empty`）
- [ ] `/kgraph/ontology` 四类标准都有数据
- [ ] 导入一份课程文档后，`result_json.kg.node_count > 0`
- [ ] `aligned > 0`（说明对齐命中了）
- [ ] 任务详情页能看到图谱预览

**宏观图谱** ✅：

- [ ] `/global-kgraph/build` 后 `/status` 显示有簇
- [ ] `/communities?level=1` 有社区报告且摘要通顺
- [ ] 新方向文本 → 出现在 `/alerts`
- [ ] 相近文本 → 不产生预警
- [ ] `/reasoning/macro-analysis` 返回有依据的诊断

---

## 五、七个最容易踩的坑

**① 没导静态本体就去测对齐** —— `aligned` 恒为 0，然后以为对齐算法坏了。  
**先跑 `/ontology/seed`。**

**② 拿非课程类文档去测** —— prompt 是产教融合专用的。抽不出东西不是 bug。

**③ 以为 Neo4j 连上了，其实连不上** —— 一定先看 `/kgraph/health` 的 `driver` 与 `ok`。

**④ 导入完立刻去看图谱** —— 它是**最后一步异步任务**（92%），  
任务显示完成时可能还没跑完。**刷新一次。**

**⑤ 以为「学生差距分析」能测** —— `Student` / `CompetencyBaseline` 没有写入点，  
传 `student_no` 也拿不到数据。**目前只能测「岗位要求 vs 知识库覆盖」。**

**⑥ 拿一两条文本去测宏观图谱** —— 聚类需要数据量。  
`build` 建议 **≥ 20 条**，`ingest` 一次 1~200 条。

**⑦ 换了本地向量模型/服务地址，却没重算概念向量** —— 存量概念向量还是旧模型的，  
查询向量已是新模型的；**维度同为 1024 所以不报错**，只是相似度静默变噪声、`aligned` 暴跌。  
**开一次 `/kgraph/health` 看 `vector_check.status`**：`stale` 就说明要重算 ——  
跑 `/ontology/seed` 带 `{"force": true}`（见第一节与  
`knowledge-graph-construction.md` 第八节运维步骤）。

---

## 六、用 Swagger UI 更快

上面所有 curl 都可以在 **`http://127.0.0.1:8000/docs`** 里点：

| 分组   | 端点                                                                                                     |
| ---- | ------------------------------------------------------------------------------------------------------ |
| 微观图谱 | `/api/v1/kgraph/health`、`/ontology/seed`、`/ontology`、`/reasoning/gap-analysis`                         |
| 宏观图谱 | `/api/v1/global-kgraph/status`、`/build`、`/ingest`、`/communities`、`/alerts`、`/reasoning/macro-analysis` |

**建议的测试顺序**：

```
health（确认存储）
  → ontology/seed（导标准）
  → 导入一份课程文档（走完整流程，测最真实的链路）
  → 看任务详情 + result_json.kg
  → gap-analysis（微观推理）
  → global-kgraph/build（宏观冷启动，手动喂文本）
  → communities / alerts（看宏观结果）
  → macro-analysis（宏观问答）
```

**先把微观那条走通，再测宏观** —— 微观是导入流程里的真实链路，  
宏观是独立 API、可以脱离文档单独测。
