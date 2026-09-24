# 全局宏观洞察图谱引擎（Global GraphRAG）

与微观技能差距引擎（`/api/v1/kgraph/*`）**独立并存**的第二套图谱引擎：
面向教务处长/院长/专业带头人的全校性宏观趋势洞察与技术脱节战略分析。
零侵入：不引用微观引擎任何模块，图存储用全新标签
（:KnowledgeCluster / :CommunityReport / PART_OF_COMMUNITY /
HIERARCHY_PARENT，与微观 11 类标签零交集），Mock 模式使用独立 SQLite 文件。

## 算法流水线

```
模块1 聚类降维   denoise（套话/短文本过滤）→ L2 归一化
                → MiniBatchKMeans partial_fit 流式（每批 1000~5000）
                → centroids.npy 持久化（K×D 单位向量）
模块2 Map        全量切片 × 中心矩阵点积分发归档 cluster_{id}.txt
                → 哈希未变簇跳过 LLM；变化簇生成 600~800 字
                  【能力簇结构化分析报告】（学科方向/知识点与实训工具/
                  共性薄弱与技术滞后）
                → 中心再聚两层：细粒度簇→课程群(L2)→专业大类(L3)，
                  :CommunityReport + PART_OF_COMMUNITY + HIERARCHY_PARENT
模块3 增量分流   新文本向量 × centroids 点积：
                >= 0.85 → 归簇 + 后台线程异步重写该簇摘要
                <  0.85 → 新簇 K+1、扩展 centroids.npy、
                  alert="uncovered_industry_skill" 教研预警
模块4 Reduce     Map：按问题关键词并行加载社区报告与预警簇（上限可配）
                → LLM 融合四节战略诊断（共性总结/技术重叠度/
                  全校性脱节漏洞/专业集群建设建议）
```

数学等价性：文本向量进入 KMeans 前强制
`sklearn.preprocessing.normalize(X, norm="l2", axis=1)`，由恒等式
d(u,v)² = 2 − 2·cos(θ) 保证欧氏距离语义等于余弦相似度（测试锁定）。

## 接口（/api/v1/global-kgraph/*）

- `POST /build`：冷启动 `{texts, embeddings?}`（向量缺省时在线生成）；
- `POST /ingest`：增量 `{texts, source_name}`（分流+预警）；
- `POST /reasoning/macro-analysis`：`{question, top_communities?}`；
- `GET /status | /communities | /alerts`。

## 测试（tests/test_global_graph.py，17 个）

L2 单位模长 / d²=2−2cos 恒等式 / 模长无关聚类语义 / 去噪 /
流式 partial_fit 批次与中心持久化（单位向量）/ 簇归档 /
摘要与 3 级层次拓扑 / 哈希跳过（二次构建 LLM 调用=0）/
≥0.85 归簇 / <0.85 新簇+预警+centroids 扩展 / Map-Reduce 问答 /
无 LLM 降级 / 空图提示 / 隔离三断言（不 import 微观模块、标签/关系
与微观白名单不相交、Mock 独立文件）。

微观引擎回归：tests/test_knowledge_graph.py 19/19 通过。
