# 产教融合知识图谱（推理问答版，2026-09 重构）

旧图谱子系统（graph_store / kg_extractor / 旧 6 类实体 Schema）已**完全移除**，
本文件描述按新 Schema 规范重写的独立子系统。

## 架构（app/services/knowledge_graph/）

| 文件 | 职责 |
| --- | --- |
| schema.py | 11 Label / 11 Relationship 白名单（严格按规范，safe_label/safe_relationship 是 Cypher 拼接的唯一防注入边界）+ UNIQUE/索引语句 |
| store.py | Neo4jGraph（约束初始化 + 参数化执行 + all_nodes/all_rels）；工厂 `get_graph()` 是进程级单例，只有 Neo4j 一种实现，连不上直接抛错（假存储已于 2026-10-12 删除） |
| seed_data.py | 真实权威标准种子（见下「数据来源」） |
| ontology.py | 静态本体导入（幂等 MERGE，仅管理员动作；**全平台共享一份，任何租户触发都不重复建**）+ 向量对齐桥梁（cosine >= 阈值 建 RESOLVED_TO；无向量服务降级精确匹配，宁缺毋滥） |
| ingestion.py | LLM 抽取课程结构（白名单清洗）+ ETL 写入（**静态层只 MATCH**，MERGE 仅动态层）+ provenance 幂等 + `build_for_task` 导入后置入口 |
| reasoning.py | 防御性 OPTIONAL MATCH 证据链（学生基线+课程覆盖+实训工具+岗位标准技能）+ 确定性 Gap 集合差 + LLM 四段式推理（基线肯定/差距推导/工具脱节/弥补方案），LLM 缺失降级纯规则结果 |

## 接口（/api/v1/kgraph）

- `POST /kgraph/reasoning/gap-analysis`：`{question, course_names,
  target_job_role, student_no?}` → `{evidence, gap, answer, degraded}`；
- `POST /kgraph/ontology/seed`（超管，幂等）：导入真实标准；
- `GET /kgraph/ontology`：静态层浏览；`GET /kgraph/health`：驱动与降级状态 +
  **概念向量自检**（`vector_check`：存量概念向量与当前向量服务是否同一空间，
  `ok` / `stale` / `empty` / `unavailable`，只读、失败降级、结果缓存 5 分钟）。
- 知识库文档图谱预览（前端可视化）沿用
  `GET /knowledge/{kb}/import-tasks/{task}/graph`，返回新 Schema 子图。

## 与主流程的隔离

- 导入向导的 enable_kg 后置任务换到新引擎（result_json["kg"] 结构不变，
  前端零适配）；抽取/写入失败独立兜底，绝不打断解析与向量化；
- 多租户：所有节点/关系带 tenant_id 属性，读取路径（预览/推理/对齐）强制
  按当前用户租户过滤；**唯一例外是静态本体层**（见下节，它只含公开权威标准）；
- 向量 RAG、文档解析、分块、Embedding、存储适配器：零改动。

## 静态本体层：全平台共享（方案 B，2026-10-12）

**产品口径**：人社部职业技能标准 / 教育部 1+X 证书标准 / 国家标准岗位与技能概念，
是**全平台同一份**的公共基础设施 —— 权威标准不因租户而异，租户也不自定义本体。

据此，静态层四类（`schema.STATIC_LABELS`：IndustryStandard / JobRole /
RequiredSkill / IndustrySkillConcept）与其内部关系（`schema.STATIC_RELATIONSHIPS`：
MANDATES / QUALIFIES / ALIGNS_WITH）**全平台共享一份**：

- **写入**：`_seed_neo4j` 的 MERGE 键只用 `id`（不带 tenant_id），并显式命名对齐；
  节点上的 `tenant_id` 用 `coalesce(n.tenant_id, $t)` 记「谁先灌的」，**只是溯源、
  不参与任何过滤**；
- **读取**：静态层**豁免租户过滤** —— `store.all_nodes` 条件是「本租户 OR 静态层」，
  `store.all_rels` 是「本租户 OR 静态层关系」，`reasoning._EVIDENCE_CYPHER` 的
  `MATCH (jr:JobRole)` 与 `ingestion` 的 `MATCH (c:IndustrySkillConcept {id})` 都不带租户；
  租户私有的动态层（课程/知识点/实训/工具/学生/基线）**照旧严格隔离**。

**为什么必须这样**（踩过的坑，`知识图谱` 最隐蔽的一类故障）：11 个 Label 的唯一约束是
`REQUIRE n.id IS UNIQUE`（不含 tenant_id），而旧实现把静态层当租户私有一份来 MERGE
`{id, tenant_id}` —— 第二个租户灌本体时必然 `ConstraintValidationFailed`；更麻烦的是
**读路径不报错**：`load_concept_embeddings(T)` 恒空 → 对齐恒不命中 → 图里一条
`RESOLVED_TO` 都没有 → 差距分析里「课程覆盖概念集」恒空 → Gap 恒等于岗位要求全集，
界面一本正经输出「你什么都缺」。全程 HTTP 200，所以单租户部署下永远发现不了。

**安全依据**：静态层只含公开行业标准与公共技能概念体系，**不含任何租户私有数据**；
租户自己的内容全部落在动态层，仍然按 tenant_id 前置剪枝。
**边界（不要再扩大豁免）**：新增静态 Label 必须同时进 `STATIC_LABELS` / 索引语句，
并在评审时确认「它确实是全平台公开标准」；租户自定义本体不在方案 B 内 ——
那需要改走「复合唯一 (id, tenant_id)」的方案 A。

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

## 测试（tests/test_knowledge_graph.py，30 个）

Schema 白名单与注入拒绝 / 约束覆盖 / 种子网络与幂等（含数据污染回归）/
对齐阈值门控（精确回退 + 向量相似度边界）/ ETL 写锁静态检查 /
动态图构建与链路遍历 / 幂等重跑 / 抽取清洗（孤儿端点、自环）/ 防御性推理
（缺课缺实训缺对齐不断链、Gap 集合差含基线并入、LLM 降级与 stub 回答）/
真实 Neo4j 约束与写锁执行验证（不可达自动 skip）。

**方案 B 的多租户回归（4 个，防「第一跳就断」复发）**：
`test_multi_tenant_seed_and_load_concept_embeddings`（非 1 租户灌本体幂等成功 + 读出全量共享概念）、
`test_multi_tenant_alignment_and_ingestion`（非 1 租户建 RESOLVED_TO 跨到共享概念 + all_nodes/all_rels 可见静态层）、
`test_multi_tenant_gap_analysis`（非 1 租户召回共享岗位的标准必备技能）、
`test_shared_static_layer_is_visible_to_every_tenant`（本租户从未灌本体也能读到全套共享层）。
