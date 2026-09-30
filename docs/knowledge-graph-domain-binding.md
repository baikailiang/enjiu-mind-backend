# 知识图谱的领域绑定分析与「通用化」改造方案

> 回答两个问题：微观图谱是否写死了产教融合？宏观图谱是否也是？  
> 以及：想让图谱适配**任意文档**该怎么做。  
> 分析时间：2026-09-29

## 一、结论速览

|            | 微观图谱（`knowledge_graph/`）   | 宏观图谱（`global_graph/`） |
| ---------- | -------------------------- | --------------------- |
| **领域绑定程度** | 🔴 **完全写死**（双锁）            | 🟡 **结构通用，文案写死**      |
| 改造成本       | **中**（要动 Schema + 抽取 + 写入） | **低**（主要是改 prompt）    |
| 通用化的关键障碍   | **Schema 白名单是硬闸**          | 无结构障碍                 |

---

## 二、微观图谱：写死在**两层**，不是一层

### 第一层锁：抽取 prompt

`ingestion.py:_SYSTEM_PROMPT` 里写死了 5 类实体、4 类关系：

```
CourseInstance（课程） / KnowledgePoint（知识点）
PracticumProject（实训项目） / ToolTechnology（工具）
关系：CONTAINS / PRACTICED_BY / USES / PREREQUISITE_OF
```

而且 prompt 开头就限定了文档类型：

> 从给定的文档（**培养方案/课程大纲/实训指导书**）中抽取课程结构化信息

### 第二层锁：Schema 白名单 —— **这道才是真闸**

`schema.py` 定义 11 个 Label、11 个 Relationship，并且**强制校验**：

```python
def safe_label(label: str) -> str:
    """Label 白名单 + 字符校验（拼 Cypher 前必须过这里）。"""
    if label not in NODE_LABELS or not set(label) <= _CYPHER_IDENTIFIER:
        raise ValueError(f"非法节点 Label（不在 Schema 白名单）：{label!r}")
    return label
```

**注意 `raise`** —— 不在白名单里直接抛异常。所以：

> **就算你改了 prompt 让它抽别的实体，也写不进图里** —— 会被 `safe_label` 拦下。

**这是刻意的设计**（白名单是 Cypher 注入的第一道防线），  
但它也意味着**微观图谱的领域是编译期确定的**。

### 第三层（隐性）：对齐层

`ontology.py` 把知识点对齐到 `IndustrySkillConcept`，数据来自  
`seed_data.py` 的**人社部 / 教育部 1+X 真实标准**。

对非教育类文档，这一层**没有意义** —— 没有可对齐的标准。

### 还有：写入逻辑也是写死的

`_ingest_neo4j` 里是 5 个显式的循环（课程 / 知识点 / 实训 / 工具 / 先修），  
`_clean_extraction` 也是 5 个固定字段。**加一类实体要改代码，不是改配置。**

---

## 三、宏观图谱：结构是通用的，只有文案是产教融合的

### 通用的部分 ✅

| 环节                                            | 为什么通用          |
| --------------------------------------------- | -------------- |
| 去噪 / L2 归一化                                   | 纯文本处理          |
| MiniBatchKMeans 聚类                            | 数学，与领域无关       |
| `:KnowledgeCluster` / `:CommunityReport` 两个标签 | **抽象概念**，不绑定领域 |
| 增量分流（≥0.85 归簇 / <0.85 新簇）                     | 机制通用           |
| Map-Reduce 问答                                 | 模式通用           |

### 写死的部分 ❌

| 位置                              | 写死的内容                                                      |
| ------------------------------- | ---------------------------------------------------------- |
| `summarizer.py:_SUMMARY_PROMPT` | 「你是**高校教学诊断专家**」「来自**培养方案、课程大纲、实训指导书**」「【一、学科方向与**代表课程**】」 |
| 层次命名                            | L2 = **课程群**，L3 = **专业大类**（写死在 `title_prefix` 里）           |
| 预警标签                            | `uncovered_industry_skill`（**产业**技能）                       |
| `reasoning.py` 的 prompt         | 「各**专业/课程群**」「**全校性**脱节漏洞」                                 |
| **硬编码关键词表**                     | `["实训", "课程", "专业", "培养方案", "安全", "网络", ...]`              |

**结论**：宏观图谱的**引擎是通用的**，产教融合只是它的**一层皮**。  
**改 prompt + 关键词表 + 层次命名，就能换成别的领域** —— 不用动结构。

---

## 四、通用化的三条路（微观图谱）

### 方案 A：预置多套 Schema，导入时选（✅ 推荐）

**做法**：把「Schema + prompt + 写入映射」打包成**域配置**，预置几套：

```python
DOMAINS = {
    "edu_industry": Domain(   # 现有的产教融合
        labels=["CourseInstance", "KnowledgePoint", ...],
        prompt=_EDU_PROMPT,
        writer=ingest_edu,
    ),
    "enterprise": Domain(     # 企业知识库：部门/流程/制度/系统
        labels=["Department", "Process", "Policy", "System"],
        prompt=_ENTERPRISE_PROMPT,
        writer=ingest_generic,
    ),
    "tech_doc": Domain(       # 技术文档：模块/接口/配置项/依赖
        labels=["Module", "API", "ConfigItem", "Dependency"],
        prompt=_TECH_PROMPT,
        writer=ingest_generic,
    ),
    "generic": Domain(        # 兜底：只有实体和关系
        labels=["Entity", "Concept"],
        prompt=_GENERIC_PROMPT,
        writer=ingest_generic,
    ),
}
```

导入向导加一个「知识域」下拉 → 选中哪套就用哪套的 prompt 和 label。

**优点**：

- 改动可控（`schema.py` 的 `NODE_LABELS` 变成各域的并集，白名单机制**保留**）
- 每套域的抽取质量有保证（prompt 是针对该域调过的）
- 不需要 LLM 自己设计 Schema，**稳定**

**成本**：中。要动 4 个地方（schema 白名单 / prompt 表 / 抽取清洗 / 写入映射），  
但每处都是「把写死的换成查表」。

### 方案 B：LLM 动态生成 Schema（灵活但代价高）

**做法**：两步走 ——

1. 先给 LLM 看文档样本，让它**提议**实体/关系类型
2. 人工确认（或自动放行）→ 用这套 Schema 做正式抽取

**优点**：任何文档都能处理，不需要预置域。

**致命问题**：**Schema 白名单必须放开** —— 而白名单正是 Cypher 注入的第一道防线。  
虽然 `_CYPHER_IDENTIFIER` 字符校验还在（能挡住注入），但**图的形状不再可控**：  
同一批文档跑两次可能得到两套 Schema，图谱会碎片化。

**建议**：**只在方案 A 的 `generic` 域满足不了、且用户明确接受风险时**才考虑。

### 方案 C：只做通用实体，不预设 Schema

**做法**：只抽「实体 + 关系」两类，标签固定为 `:Entity` / `:RELATED`，  
类型信息放进**属性**而不是 Label。

**优点**：白名单天然通用，**一行 Schema 都不用改**。

**代价**：丢掉领域语义 —— 查不出「这门课包含哪些知识点」，  
只能查出「A 和 B 有关系，关系类型叫 CONTAINS」。**图谱的价值大幅缩水。**

**建议**：作为 `generic` 兜底域的实现方式（配合方案 A）。

---

## 五、推荐的落地路径

### 第 1 步：宏观图谱先通用化（成本最低，收益立竿见影）

只改 4 个地方：

1. `summarizer.py:_SUMMARY_PROMPT` —— 抽出「领域描述」变量
2. 层次命名 —— L2/L3 的名称改成配置（`课程群` / `专业大类` → 可配）
3. 预警标签 —— `uncovered_industry_skill` → `uncovered_domain_concept`（或配置）
4. `reasoning.py` 的关键词表 —— 改成配置项

**建议同时**：给 `GlobalGraph` 加一个 `domain` 参数，配置段里加  
`GLOBAL_KGRAPH_DOMAIN`，默认 `edu_industry`。

**预期工作量**：小。**结构一行不用改。**

### 第 2 步：微观图谱引入「域配置」

1. `schema.py`：`NODE_LABELS` 变成**各域 label 的并集**，  
   `safe_label` 增加一个 `domain` 参数做二次校验（域内的才放行）
2. 新建 `domains.py`：`Domain` 数据类 + 预置几套
3. `ingestion.py`：`_SYSTEM_PROMPT` → `domain.prompt`；  
   `_clean_extraction` / `_ingest_neo4j` 改成按 `domain.fields` 遍历（通用写入器）
4. 导入向导：解析策略步骤加「知识域」下拉（**这一步要动前端**）

**预期工作量**：中。**核心是把「写死的 5 个循环」改成「按域配置遍历」。**

### 第 3 步：对齐层改成可选

非教育类文档没有标准可对齐。加一个判断：

- 域配置里声明「有无标准本体」→ 没有就**跳过对齐**，`aligned` 恒为 0 是正常的
- 避免现在这种「对齐不到就以为坏了」的困惑

---

## 六、几个必须提醒的取舍

**① 通用化会牺牲抽取质量**  
现在的 prompt 是**针对课程文档调过的** —— 换成通用的「从任意文档抽实体」，  
准确率会明显下降。**这是方案 A（预置域）优于方案 B（动态 Schema）的核心原因**：  
每个域都能单独调 prompt。

**② 白名单不能为了灵活而放开**  
`raise` 那道闸是 Cypher 注入的第一道防线。要放开也只在 `generic` 域内放开，  
并且**保留字符校验**。

**③ 一个知识库最好只用一个域**  
不同域抽出来的节点 Label 不同，混在一个 KB 里会让图谱语义混乱。  
如果确实要混，建议在节点上加 `domain` 属性做隔离。

**④ 现在的架构其实留了余地**  
`ProgramMajor`（专业/知识库）这个节点说明作者**已经考虑了「一个库一个专业」**，  
只是没继续往上抽象成「一个库一个域」。**方案 A 是顺着这个思路走一步。**

---

## 七、一句话回答

- **微观图谱**：是的，**完全写死**产教融合 —— prompt 和 Schema 白名单两道锁，  
  而且写入逻辑是 5 个硬编码循环。
- **宏观图谱**：**引擎通用**，产教融合只是 prompt 和命名上的一层皮，**改文案即可**。
- **要适配任意文档**：推荐**预置多套域配置**（方案 A）——  
  保住白名单安全性和抽取质量，代价是要动 schema / 抽取 / 写入 / 前端四处。
