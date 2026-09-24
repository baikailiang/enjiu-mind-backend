# 产教融合知识图谱（推理问答版，2026-09 重构）

旧图谱子系统（graph_store / kg_extractor / 旧 6 类实体 Schema）已**完全移除**，
本文件描述按新 Schema 规范重写的独立子系统。

## 架构（app/services/knowledge_graph/）

| 文件 | 职责 |
| --- | --- |
| schema.py | 11 Label / 11 Relationship 白名单（严格按规范，safe_label/safe_relationship 是 Cypher 拼接的唯一防注入边界）+ UNIQUE/索引语句 |
| store.py | Neo4jGraph（约束初始化 + 参数化执行 + all_nodes/all_rels）与 MockGraph（SQLite）；工厂 `get_graph()` 按 KGRAPH_STORE_TYPE=auto 自动选择，Neo4j 不可达降级 Mock + warning |
| seed_data.py | 真实权威标准种子（见下「数据来源」） |
| ontology.py | 静态本体导入（幂等 MERGE，仅管理员动作）+ 向量对齐桥梁（cosine >= 0.85 建 RESOLVED_TO；无向量服务降级精确匹配，宁缺毋滥） |
| ingestion.py | LLM 抽取课程结构（白名单清洗）+ ETL 写入（**静态层只 MATCH**，MERGE 仅动态层）+ provenance 幂等 + `build_for_task` 导入后置入口 |
| reasoning.py | 防御性 OPTIONAL MATCH 证据链（学生基线+课程覆盖+实训工具+岗位标准技能）+ 确定性 Gap 集合差 + LLM 四段式推理（基线肯定/差距推导/工具脱节/弥补方案），LLM 缺失降级纯规则结果 |

## 接口（/api/v1/kgraph）

- `POST /kgraph/reasoning/gap-analysis`：`{question, course_names,
  target_job_role, student_no?}` → `{evidence, gap, answer, degraded}`；
- `POST /kgraph/ontology/seed`（超管，幂等）：导入真实标准；
- `GET /kgraph/ontology`：静态层浏览；`GET /kgraph/health`：驱动与降级状态。
- 知识库文档图谱预览（前端可视化）沿用
  `GET /knowledge/{kb}/import-tasks/{task}/graph`，返回新 Schema 子图。

## 与主流程的隔离

- 导入向导的 enable_kg 后置任务换到新引擎（result_json["kg"] 结构不变，
  前端零适配）；抽取/写入失败独立兜底，绝不打断解析与向量化；
- 多租户：所有节点/关系带 tenant_id 属性，读取路径（预览/推理/对齐）强制
  按当前用户租户过滤；
- 向量 RAG、文档解析、分块、Embedding、存储适配器：零改动。

## 数据来源（真实标准，2026-09 检索；2026-09-22 大规模扩充）

静态本体规模（扩充后）：**13 标准 / 11 岗位 / 98 必备技能（L1×8/L2×58/L3×32）/
129 技能概念（11 个分类）/ 333 条静态关系**；Demo 期 38 个旧 id 全部保留，幂等升级。

- 人社部（OSTA 官网）：计算机程序设计员（2022 版）、工业机器人系统操作员、
  工业机器人系统运维员、大数据工程技术人员（2021 版，与工信部联合）、
  人工智能训练师（4-04-05-05，2021.12，含数据标注员工种）
- 工信部教育与考试中心（miiteec.org.cn）：1+X《Web 前端开发（中级）》
  （工信部编写，初/中/高三级）、《计算机软件测试师职业能力等级评价标准》
- 教育部 1+X：JavaWeb 应用开发（中级）、Web 应用软件测试（中级，配套教材
  五单元：环境/工具/功能/自动化/性能）、云计算平台运维与开发（中级，
  南京五十五所）、大数据分析与应用（中级）、工业机器人操作与运维（中级）、
  工业机器人应用编程（中级，赛育达配套教材 ABB/FANUC）

## 写锁规范（防死锁）

ETL 期间静态层（IndustryStandard / JobRole / RequiredSkill /
IndustrySkillConcept）**只出现在 MATCH 子句**；MERGE 仅作用于动态层节点与
关系（含知识点→概念的 RESOLVED_TO：概念侧 MATCH、关系侧 MERGE）。
`tests/test_knowledge_graph.py` 用源码静态检查 + 真实 Neo4j 执行双重验证。

## 测试（tests/test_knowledge_graph.py，19 个）

Schema 白名单与注入拒绝 / 约束覆盖 / 种子网络与幂等（含数据污染回归）/
对齐阈值门控（精确回退 + 向量相似度 0.85 边界）/ ETL 写锁静态检查 /
动态图构建与链路遍历 / 幂等重跑 / 抽取清洗（孤儿端点、自环）/ 防御性推理
（缺课缺实训缺对齐不断链、Gap 集合差含基线并入、LLM 降级与 stub 回答）/
真实 Neo4j 约束与写锁执行验证（不可达自动 skip）。
