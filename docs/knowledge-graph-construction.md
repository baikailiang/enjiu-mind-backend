# 知识图谱构建逻辑说明

> 代码位置：`app/services/knowledge_graph/`（7 个文件）
>   
> 相关：`app/services/import_task_service.py`、`app/api/v1/endpoints/kgraph.py`
>   
> 核对时间：2026-09-29

## 一、一句话概括

**从文档正文里用大模型抽「课程 / 知识点 / 实训项目 / 工具」四类实体及其关系，
  
对齐到国家标准概念，然后写进图数据库** —— 它挂在导入流水线的**最后一步**，
  
是 `enable_kg` 开启才跑的可选后置任务，**失败不影响文档导入与检索**。

## 二、在导入流水线里的位置

```
上传 → 解析（PDF/OCR/ASR）→ 向量化 → 知识概览(88%) → 【知识图谱(92%)】→ 完成
                                                          ↑ 本模块
```

- **触发条件**：向导里勾了「构建知识图谱」→ 提交的 config 带 `enable_kg: true`
- **服务端总开关**：`settings.KG_BUILD_ENABLED`（关掉后一律按未开启处理）
- **入口**：`import_task_service._build_knowledge_graph()` → `ingestion.build_for_task()`
- **产物**：写进任务行 `result_json["kg"]`，形如
    
  `{status, node_count, edge_count, aligned, model, store}`

## 三、图的三层结构

这是理解整个模块的**前提** —— 图不是一张平铺的网，而是**三层**：

| 层             | 节点                                                                                                                                  | 谁能写                    | 内容来源                                        |
| ------------- | ----------------------------------------------------------------------------------------------------------------------------------- | ---------------------- | ------------------------------------------- |
| **静态本体层**（只读） | `IndustryStandard`（行业标准）<br />`JobRole`（岗位）<br />`RequiredSkill`（岗位要求技能）                                                            | **只允许 MATCH**          | `seed_data.py` 的真实标准种子<br />（人社部 / 教育部 1+X） |
| **对齐桥梁层**     | `IndustrySkillConcept`（技能概念）                                                                                                        | 导入种子时写                 | 由静态层派生，带向量                                  |
| **动态实例层**     | `ProgramMajor`（专业/知识库）<br />`CourseInstance`（课程）<br />`KnowledgePoint`（知识点）<br />`PracticumProject`（实训项目）<br />`ToolTechnology`（工具） | **ETL 可 MERGE/CREATE** | 本次文档 LLM 抽出来的                               |

**为什么静态层禁止写入**（`schema.py:51` 的原话）：

> 只读静态层（高并发写入下禁止对它们 MERGE/CREATE，杜绝死锁）

也就是说：**标准是标准，文档是文档** —— ETL 只负责把文档抽成动态节点，
  
再通过「对齐」把动态知识点**挂到**标准概念上，而不是去改标准。

关系类型（`schema.py` 定义，共 11 种）关键几条：

```
HAS_COURSE        专业 → 课程
CONTAINS          课程 → 知识点
PRACTICED_BY      课程 → 实训项目
USES              实训项目 → 工具
PREREQUISITE_OF   课程 → 课程（先修）
RESOLVED_TO       知识点 → 技能概念（对齐产生）
```

## 四、执行流程（5 步）

### 步骤 1：分批（`_build_batches`）

复用**分块模块**（和索引分块同一套参数）：

```python
options = text_chunker.options_from_config(config)
chunks = text_chunker.chunk_markdown(markdown, options)
```

然后把块**打包成批**，每批不超过 `KG_CHARS_PER_CALL = 1600` 字，
  
最多 `KG_MAX_CALLS_PER_DOC = 30` 批（超出部分直接丢弃）。

**为什么要分批**：一份培养方案可能几万字，一次塞给模型既超上下文、
  
抽出来的东西也会互相干扰。分批后每批独立抽取，最后合并。

### 步骤 2：LLM 抽取（`extract_course_structure`）

每批调一次模型，system prompt 是**强约束**的：

- **只能用给定的实体与关系类型，不得发明新类型**
- 只输出一个 JSON 对象（不要解释文字、不要代码块标记）
- 只抽取文档**明确表达**的内容，不推测
- 实体名用规范简称，同一实体只输出一次
- 关系两端的实体名必须能在对应列表里找到

模型返回后经过 `_parse_json()` 的**三层容错**：

````python
candidates = [原文]
+ 从 ``` 代码块里抠出来的内容
+ 从第一个 { 到最后一个 } 之间的内容
````

逐个尝试 `json.loads`，第一个成功的就用。

**模型选择**：`_resolve_llm(db, config)` —— 优先用向导里给「知识图谱」
  
单独指定的模型（config 的 `kg_model_id`），没指定就用全局默认记录。

**调用方式**：`_chat_text()` **按接口地址路由**到三家 SDK（阿里云 / 智谱 / 火山），
  
其余走 OpenAI 兼容的 httpx。`temperature=0.1`（抽取任务要稳定，不要发挥）。

**失败处理**：

- 单批失败**重试** `KG_LLM_MAX_RETRIES = 2` 次（间隔 1 秒）
- 重试仍失败 → **跳过这一批**，记 warning，继续下一批
- **只有全部批次都失败**才抛异常

> 这个设计很关键：一份 30 批的文档，第 7 批抽不出来，剩下 29 批的结果照样入库 ——
>   
> 不会因为一批坏掉整份文档白跑。

### 步骤 3：对齐（`resolve_texts`）

把抽出来的**知识点名**对齐到**标准技能概念**：

```python
kp_texts = [kp["name"] for kp in extraction.knowledge_points]
alignments = resolve_texts(kp_texts, tenant_id=tenant_id)
```

算法（`ontology.py:200`）：

- 用**向量相似度**（cosine），阈值 `KGRAPH_ALIGN_THRESHOLD = 0.70`（实际生效值，见第八节配置速查）
- **两侧向量必须同源**：概念向量（种子导入时算）与查询向量（对齐时算）都固定用**本地部署的
  bge-m3**（`embedding_client.local_model_config()`，1024 维，地址 `LOCAL_EMBEDDING_API_BASE`）。
  知识库级向量模型（`resolve_kb_embedding_model`）只管文档切片与检索，**不进这条链路** ——
  否则 A 库配 X 模型、B 库配 Y 模型时，全平台共享的那一份概念向量只能对其中一个库有效。
  ⚠️ 换本地向量模型/换 `LOCAL_EMBEDDING_API_BASE` 后**必须重算概念向量**，见第八节。
- 命中 → 产出 `AlignmentResult(text, concept_id, concept_name, similarity)`
- **没有向量服务时降级为「规范化精确匹配」** —— 命中就是 1.0，不命中就是不命中，
    
  **不猜**（宁可漏，不可错）。所以「命中率突然暴跌」有两个可能原因：向量服务不可用，
  或阈值不合适 —— 排查时两个都要看（向量服务不可用时日志里有 `对齐 embedding 不可用`）

对齐结果回填 `kp_node_id`，供 ETL 建 `RESOLVED_TO` 关系。

> 对齐是**这座桥的意义所在**：没有它，图谱里只有「这份文档讲了什么」；
>   
> 有了它，才能回答「这个知识库覆盖了哪些岗位要求」这类问题。

### 步骤 4：ETL 写入（`ingest_extraction` → `_ingest_neo4j`）

**幂等清理**（每次写入前先跑）：

```cypher
MATCH ()-[r {task_id: $t}]->() DELETE r          // 删本任务产生的关系
WITH count(r) AS _
MATCH (n) WHERE n.task_id = $t AND NOT (n)--()   // 回收因此变成孤立的节点
DELETE n
```

**用 provenance（`task_id`）标记「谁产生的」** —— 这是幂等和可回滚的基础：
  
同一个任务重跑，先清掉上次的结果再写，不会叠加。

写入顺序（每类实体都 `MERGE` 而不是 `CREATE`，避免重复节点）：

1. `ProgramMajor`（专业，id = `kb{kb_id}:program`）
2. `CourseInstance` + `HAS_COURSE` 边
3. `KnowledgePoint` + `CONTAINS` 边
4. `PracticumProject` + `PRACTICED_BY` 边
5. `ToolTechnology` + `USES` 边
6. `PREREQUISITE_OF` 边
7. **`RESOLVED_TO` 边**（对齐命中的才有）+ `similarity` 属性

节点 id 的格式（`_ids()`）：

```
kb{kb_id}:course:{课程名}
kb{kb_id}:kp:{知识点名}
kb{kb_id}:practicum:{实训名}
kb{kb_id}:tool:{工具名}
```

**注意**：id 里带**名字**，所以同一个知识库里同名实体天然合并（这正是想要的）；
  
不同知识库（`kb_id` 不同）则各自独立。

### 步骤 5：写回任务结果

```python
return {
    "status": KG_STATUS_BUILT,
    "node_count": counts["nodes"],
    "edge_count": counts["edges"],
    "aligned": counts["aligned"],
    "model": model,
    "store": get_graph().driver_name,
}
```

写进 `result_json["kg"]`，任务详情页据此展示「抽取摘要 + 可视化预览入口」。

## 五、存储：Neo4j（唯一实现）

`store.get_graph()` 是个**进程级单例工厂**，只有 Neo4j 一种实现：

```python
_graph = Neo4jGraph()      # 连不上直接抛 GraphUnavailable
```

- 连接参数来自 `NEO4J_URI` / `NEO4J_USER` / `NEO4J_PASSWORD` / `NEO4J_DATABASE`
- 图库不可用时**直接抛错**，不再降级到任何本地假存储 —— 那只会把「其实没连上」
  掩盖过去，直到检索质量出问题才被发现
- `/kgraph/health` 会如实报 `ok: false` 与原因（`degraded_reason`），健康检查本身不抛

> 以前这里有个 `KGRAPH_STORE_TYPE=auto|neo4j|mock` 开关，Neo4j 连不上会静默降级成
> SQLite 假实现（`KGRAPH_MOCK_DB_PATH`）。该开关与假实现已于 2026-10-12 整体删除。

## 六、容错：三层保险

| 层 | 位置                           | 行为                                                    |
| - | ---------------------------- | ----------------------------------------------------- |
| 1 | 单批抽取                         | 重试 2 次 → 仍失败则跳过该批                                     |
| 2 | `build_for_task`             | 整体 try/except → 返回 `{status: "failed", error}`，**不抛** |
| 3 | `_build_knowledge_graph` 调用方 | 再包一层 try/except，**最后保险**                              |

**核心承诺**：`enable_kg` 的后置任务**任何异常都不允许传导到导入主流程**。
  
图谱没建出来，文档照样能解析、向量化、检索。

## 七、清理

任务删除时调 `cleanup_task(task_id)`：按 provenance 删掉该任务的关系与孤立节点
  
（失败只记日志）。

## 八、配置项速查

| 配置                       | 默认     | 作用                        |
| ------------------------ | ------ | ------------------------- |
| `KG_BUILD_ENABLED`       | `True` | 服务端总开关                    |
| `KG_CHARS_PER_CALL`      | `1600` | 每批最大字符数                   |
| `KG_MAX_CALLS_PER_DOC`   | `30`   | 单文档最多批数（超出丢弃）             |
| `KG_LLM_MODEL`           | `""`   | 指定抽取模型（空=用模型中心默认）         |
| `KG_LLM_TIMEOUT`         | `120`  | 单次调用超时（秒）                 |
| `KG_LLM_MAX_RETRIES`     | `2`    | 单批重试次数                    |
| `KGRAPH_ALIGN_THRESHOLD` | `0.70` | 对齐相似度阈值（bge-m3 实测标定）    |
| `NEO4J_URI`              | —      | 必配；图库连不上时图谱任务如实失败     |
| `LOCAL_EMBEDDING_API_BASE` | —    | 本地 bge-m3 服务地址；**概念向量与对齐查询向量都用它** |

### 运维步骤：换向量模型 / 换本地向量服务地址后的重算

**触发条件**：改 `LOCAL_EMBEDDING_API_BASE`（换机器、换端口、换部署的模型）——
包括把本地服务从 bge-m3 换成别的 1024 维模型。

**为什么必须重算**：概念向量是**写进图谱后长期不重算**的存量数据，种子导入默认
「只在缺失时补」（`coalesce(n.embedding, $embedding)`）。换了服务以后：

- 存量概念向量还是**旧模型**算的，查询向量已经是**新模型**算的；
- 两者**维度可能一样**（都是 1024）→ 维度校验通过、接口不报错、`cosine()` 也照算；
- 于是相似度**静默变成噪声**：对齐命中率暴跌甚至全不命中，`RESOLVED_TO` 大面积缺失，
  差距分析跟着失真，**而全程没有任何异常**。

**怎么做**（管理员动作，幂等）：

```bash
# 重算全部概念 embedding（force=true 才会整体覆盖，缺省只在缺失时补）
curl -X POST -H "Authorization: Bearer <管理员token>" \
  -H "Content-Type: application/json" \
  -d '{"force": true}' \
  http://127.0.0.1:8000/api/v1/kgraph/ontology/seed
```

**注意**：`force=true` 只在**能拿到新向量**时覆盖；向量服务不可用时两种模式都保留旧值
（绝不会把已有向量写成 null）—— 所以重算后要确认向量服务是通的，否则等于没刷。

**怎么确认刷对了**：直接看 `GET /kgraph/health` 的 `vector_check` 段 —— 它抽 5 个概念，
比对「库里存的向量」与「用当前服务现算同名文本的向量」的余弦：

```json
"vector_check": {
  "status": "ok",              // ok / stale / empty / unavailable
  "checked": 5,
  "min_cosine": 1.0,           // 低于 0.95 就会判 stale
  "avg_cosine": 1.0,
  "model": "bge-m3",
  "worst_concept": "PLC控制技术",
  "detail": "存量概念向量与当前向量服务同源，正常"
}
```

`status: "stale"` 就是「换过模型但没重算」——`detail` 里直接给出该跑哪条命令。
业务侧的旁证是重跑一份课程文档，看 `result_json.kg.aligned` 是否恢复。
（体检结果缓存 5 分钟，异常态 1 分钟；`?refresh=true` 可强制重跑。）

## 九、对外接口

| 端点                                    | 作用                  |
| ------------------------------------- | ------------------- |
| `POST /kgraph/reasoning/gap-analysis` | Graph-RAG 技能差距推理问答  |
| `POST /kgraph/ontology/seed`          | 导入静态本体（管理员）         |
| `GET /kgraph/ontology`                | 浏览静态本体（标准/岗位/技能/概念） |
| `GET /kgraph/health`                  | 图存储驱动与健康状态 + **概念向量自检**（`vector_check`，仅平台超管） |

前端另有「文档图谱预览」入口（读 `result_json["kg"]`）。

## 十、几个值得注意的设计取舍

**1. 静态层只读，是并发安全的取舍**
  
高并发写入时，对同一批静态节点 MERGE 会死锁。干脆禁止 ETL 写静态层 ——
  
标准只在「导入种子」时写一次。

**2. 用 `MERGE` + 名字做 id，而不是 UUID**
  
好处：同名实体自动合并，天然去重。
  
代价：**改名会变成两个节点** —— 如果文档里同一个知识点两种叫法，
  
会被当成两个（这正是「对齐」要解决的问题，但它只对齐到标准概念，
  
不解决文档内部的同义）。

**3. 全批失败才算失败**
  
牺牲「完整性」换「可用性」—— 部分成功比全盘失败有价值。

**4. 分批边界会切断关系**
  
按 1600 字分批，如果「课程 A 是课程 B 的先修课」这句话被切到两批里，
  
这条关系就抽不出来了。**目前没有跨批合并逻辑** —— 这是已知的精度损失。

**5. 对齐只做「知识点 → 标准概念」一层**
  
课程、实训、工具都不做对齐。所以「这个知识库覆盖了哪些岗位要求」
  
只能通过知识点这条路径回答。

---

# 附：图谱的种类、能力边界与实现状态

## 一、一共有几个知识图谱？—— **两个独立引擎**

系统里有**两套完全独立、互不引用**的图谱引擎：

|       | **微观：文档知识图谱**                                                                                | **宏观：全局洞察图谱**                                   |
| ----- | -------------------------------------------------------------------------------------------- | ----------------------------------------------- |
| 代码    | `app/services/knowledge_graph/`                                                              | `app/services/global_graph/`                    |
| 粒度    | **每个知识库一张图**                                                                                 | **全租户一张图**                                      |
| 触发    | 导入流水线的 `enable_kg` 后置任务                                                                      | **独立 API**（不在导入流程里）                             |
| 路由    | `/api/v1/kgraph/*`                                                                           | `/api/v1/global-kgraph/*`                       |
| 图标签   | `ProgramMajor` / `CourseInstance` / `KnowledgePoint` / `PracticumProject` / `ToolTechnology` | `KnowledgeCluster` / `CommunityReport`          |
| 存储    | 独立配置段 `KGRAPH_*`，Neo4j                                                                      | 独立配置段 `GLOBAL_KGRAPH_*`，Neo4j（标签与微观零交集）          |
| 回答的问题 | 「**这门课/这个知识库**覆盖了什么、缺什么」                                                                     | 「**全校/全行业**的知识布局是什么、哪里脱节」                       |

`global_graph/__init__.py` 的原话：

> 与微观技能差距引擎（app/services/knowledge_graph，/api/v1/kgraph/*）
>   
> **完全独立并存**：独立目录、独立配置段、独立工作区与图存储、独立路由。
>   
> **互不引用、互不影响。**

## 二、微观图谱实现了什么

**图结构**：三层（静态本体 / 对齐桥梁 / 动态实例），见正文第三节。

**能力**：

1. **文档 → 课程结构抽取**：LLM 抽 5 类实体、4 类关系
2. **对齐到国家标准**：知识点 → `IndustrySkillConcept`（cosine ≥ 0.70，两侧向量同为本地 bge-m3）
3. **Graph-RAG 技能差距推理**（`reasoning.py`）：
   ```
   MATCH (jr:JobRole) WHERE jr.name CONTAINS $role_kw
   OPTIONAL MATCH (jr)<-[:QUALIFIES]-(rs:RequiredSkill)
   OPTIONAL MATCH (rs)<-[:MANDATES]-(std:IndustryStandard)
   OPTIONAL MATCH (std)<-[:ALIGNS_WITH]-(concept:IndustrySkillConcept)
   OPTIONAL MATCH (student:Student {...})
   OPTIONAL MATCH (student)-[:CURRENT_COMPETENCY]->(base:CompetencyBaseline)
   OPTIONAL MATCH (student)-[:HAS_ENROLLMENT]->(major:ProgramMajor)
   ```
   **全程 `OPTIONAL MATCH`** —— 某一段证据缺失时给 null 而不是让整条查询失败。
     
   然后用 LLM 做「证据链 + 差距 + 四段推理」。

**静态本体的种子**（`ontology.py`，管理员触发 `POST /kgraph/ontology/seed`）：
  
导入人社部 / 教育部 1+X 的真实标准，写 `MANDATES` / `QUALIFIES` / `ALIGNS_WITH` 关系。
  
**种子导入是单线程管理动作，允许对静态层 MERGE**；业务 ETL 期间静态层只 MATCH ——
  
这就是「写锁规范」的完整含义。

## 三、宏观图谱实现了什么（4 个模块）

| 模块       | 文件              | 做了什么                                                                             |
| -------- | --------------- | -------------------------------------------------------------------------------- |
| 1 · 聚类   | `pipeline.py`   | 去噪 → L2 归一化 → **MiniBatchKMeans 流式 `partial_fit`** → `centroids.npy` 持久化 → 簇文件归档 |
| 2 · 摘要   | `summarizer.py` | 簇摘要（**哈希跳过**没变的）+ **层次社区报告（3 级 `HIERARCHY_PARENT`）**                             |
| 3 · 增量分流 | `summarizer.py` | 新内容 ≥0.85 归入已有簇；**<0.85 开新簇 + 产出 `uncovered_industry_skill` 预警**                 |
| 4 · 宏观问答 | `reasoning.py`  | **Map-Reduce**：并行加载社区报告 → LLM 战略诊断                                               |

**端点**：

```
POST /global-kgraph/build                     全量冷启动构建（聚类+摘要+层次社区）
POST /global-kgraph/ingest                    增量分流与新型技能脱节预警
POST /global-kgraph/reasoning/macro-analysis  全局宏观战略分析问答
GET  /global-kgraph/status                    工作区与图库状态
GET  /global-kgraph/communities               层次社区报告浏览
GET  /global-kgraph/alerts                    新型技能脱节预警清单
```

**「新型技能脱节预警」是这套引擎最有产品价值的一点**：新文档里的知识点如果
  
**对不上任何已有簇**（相似度 < 0.85），说明出现了教学体系里还没覆盖的新技能方向 ——
  
系统会把它单列成预警，供教学管理者决策。

## 四、⚠️ 声明了但**没有实现**的部分

`schema.py` 里定义了 **11 个 Label**，但其中两个**没有任何写入者**：

| Label / 关系                    | 状态                                                     |
| ----------------------------- | ------------------------------------------------------ |
| `Student`                     | ❌ **只在 `reasoning.py` 里被 `OPTIONAL MATCH` 读，全项目没有写入点** |
| `CompetencyBaseline`          | ❌ 同上                                                   |
| `CURRENT_COMPETENCY`（学生 → 基线） | ❌ 无写入者                                                 |
| `HAS_ENROLLMENT`（学生 → 专业）     | ❌ 无写入者                                                 |

**这意味着**：`gap-analysis` 里的「学生当前能力」这一段证据**目前恒为 null** ——
  
推理只能基于「岗位要求 vs 知识库覆盖」做，**做不了「针对某个学生的个性化差距」**。

**好消息是这个缺口不会报错**：正因为全程 `OPTIONAL MATCH`，
  
学生数据缺失时那几段自动为空，推理照样出结果 —— 这是防御式设计的价值。

**如果要做个性化差距分析**，需要补的是：学生数据的写入链路
  
（学号 / 选课 / 能力基线），以及 `CURRENT_COMPETENCY` 的来源（测评？成绩？）。

## 五、一张图看全貌

```
                      ┌─────────────────────────────────────┐
   静态本体层（只读）    │ IndustryStandard → RequiredSkill     │  ← 种子导入
                      │        ↓ QUALIFIES                   │    （管理员）
                      │      JobRole                         │
                      └──────────────┬──────────────────────┘
                                     │ ALIGNS_WITH
                      ┌──────────────┴──────────────────────┐
   对齐桥梁层            │      IndustrySkillConcept            │
                      └──────────────┬──────────────────────┘
                                     │ RESOLVED_TO
                      ┌──────────────┴──────────────────────┐
   动态实例层            │ ProgramMajor → CourseInstance        │  ← 导入流水线
   （每个知识库一份）      │   → KnowledgePoint / PracticumProject │    （enable_kg）
                      │        → ToolTechnology              │
                      └─────────────────────────────────────┘
                                     │
   ── 以上是「微观图谱」（knowledge_graph/）──

                      ┌─────────────────────────────────────┐
   全局洞察图谱          │ KnowledgeCluster → CommunityReport   │  ← 独立 API
   （全租户一份）         │   （3 级层次 + 脱节预警）              │    （手动/定时）
                      └─────────────────────────────────────┘
```


```

**两套引擎不共享存储、不互相调用** —— 这是刻意的架构选择，
让宏观分析的数据量增长不会拖慢每次导入。
