# 按知识库重建索引（重新向量化）设计方案

> 状态：设计稿，未实施  
> 背景：知识库允许改绑向量模型，但 Milvus 集合里不记录向量出自哪个模型，  
> 换模型后存量数据与新查询不在同一向量空间，检索静默失效（详见本文第 1 节）。

## 1. 要解决的问题

`knowledge_bases.embedding_model_id` 可随时修改。但：

- 写入用「当时」的模型，检索用「现在」的模型；
- 集合按**向量维度**分开（`collection_name_for(dim)`），集合 schema 的 17 个字段里  
  **没有任何模型标识**；
- 于是改模型后必然出现两种静默故障：
  - **同维度换模型** → 同一集合新旧混存，余弦相似度数值无意义，检索质量崩溃；
  - **异维度换模型** → 旧数据留在旧集合，新查询只查新集合，**旧文档检索不到**。

现有防护全部缺失：`_validate_embedding_model` 只校验「必须是启用中的向量模型」，  
全仓库没有重建索引机制，改模型时无警告无提示。

**本方案提供「按知识库重建索引」的能力**，让用户换模型后能把存量数据重新向量化。

## 2. 范围

**做**：

- 按知识库触发重建，把该库下所有已成功导入的文档用**当前**向量模型重新向量化；
- 重建过程可观测（进度、失败原因）、可重试、幂等；
- 改向量模型时检测并提示。

**不做**（明确排除，避免范围蔓延）：

- 不重建知识图谱（图谱数据在 Neo4j，与 Milvus 独立；图谱的 `RESOLVED_TO` 边基于旧模型  
  的对齐结果，重建后两者会不一致，另开功能处理）；
- 不重建知识概览（`summary` / `key_points` 是 LLM 产物，与向量模型无关）；
- 不自动迁移存量集合（不删旧集合，只按 `task_id` 清记录）。

## 3. 三条硬约束（决定了方案形态）

### 约束 1：音视频无法「只重新向量化」

`document_indexer.index_markdown` 只吃 markdown 字符串，所以**文档 / 图片可以轻量重建**  
（读 `content.md` → 重新分块 → 重新向量化）。

但音视频不是：

```python
# import_task_service._index_audio_segments
audio_indexer.index_segments(..., segments=result.audio_segments, ...)
```

`ParseResult.audio_segments` / `video_segments` / `visual_shots` **只存在于内存，不落库**。  
`content.md` 里只有扁平的 `[00:01:23] 说话人：正文`，**毫秒级时间轴已丢失**，  
反解析会损失精度。

→ **音视频必须重新解析**（重跑 ASR / 画面理解）。

### 约束 2：必须先删后写

`milvus_client.delete_by_task(task_id)` **不传 `dim` 时会遍历所有候选集合**  
（原名 + 各维度后缀）。如果先写新的再删旧的，会把刚写进去的新向量一起删掉。

→ 顺序固定为：**先 `delete_by_task(task_id)` 清干净，再写入新向量**。  
中途失败只是「该文档暂时没有向量」，`content.md` 还在，重跑即可恢复。

### 约束 3：重建期间检索结果不完整

异维度重建时新旧集合并存，检索只查新维度集合 → **尚未重建完的文档检索不到**。  
同维度重建时「先删后写」之间也有短暂空窗。

→ 重建必须**整库一次性完成**，且在 UI 上明确提示「重建期间检索结果不完整」。  
不要设计成「逐个文档慢慢重建」。

## 4. 方案总览

```
POST /knowledge/{kb_id}/reindex
  │  ① 权限校验（can_manage_row）
  │  ② 就绪校验（向量化服务 / Milvus 可用，否则 400）
  │  ③ 取该 kb 下 status=success 的任务
  │  ④ 每个任务插一行 task_type="reindex"（共享新 batch_id，parent_task_id=原 task_id）
  │  ⑤ run_reindex_task.delay(new_task_id)
  └─→ 202 { batch_id, total }

Celery: run_reindex_task(task_id)
  ├─ claim_task(db, task_id, worker_id)        复用现有状态机
  ├─ 定位原任务（parent_task_id）
  ├─ 解析向量模型 → embedding_config            resolve_kb_embedding_model + config_from_model
  ├─ 按文件名分流：
  │    ├─ 文档 / 图片 → 轻量重建
  │    │     task_markdown_file(原任务) → index_markdown(...)
  │    └─ 音视频     → 完整重建
  │         重新解析（ASR / 画面理解）→ index_segments / index_video
  ├─ milvus_client.delete_by_task(原 task_id)   ← 先删（在所有写入之前）
  └─ update_progress(...)                       复用进度上报
```

## 5. 详细设计

### 5.1 任务建模：复用 `knowledge_import_tasks`，新增 `task_type="reindex"`

不新建表。理由：`claim_task` / `update_progress` / 失败重试 / 前端任务列表全都是现成的，  
新表要重写一遍。

| 字段                                              | 重建任务里填什么                                   |
| ----------------------------------------------- | ------------------------------------------ |
| `task_id`                                       | 新生成的 uuid                                  |
| `task_type`                                     | `"reindex"`                                |
| `parent_task_id`                                | **原任务的 task_id**（重建的溯源，也是取 content.md 的依据） |
| `batch_id`                                      | 本次重建批次的新 uuid（一次重建 = 一个批次）                 |
| `kb_id` / `filename` / `tenant_id` / `owner_id` | 从原任务复制                                     |
| `config`                                        | 从原任务复制（保证**分块策略不变**，只换模型）                  |
| `scope_type` / `scope_id` / `visibility`        | 从原任务复制（权限标签必须与原来一致）                        |
| `status` / `current_stage` / `progress`         | 走现有状态机                                     |

⚠️ 取正文时用 `parent_task_id` 指向的原任务（`task_markdown_file(原任务)`），  
不要用重建任务自己的 `markdown_path`（那是空的）。

⚠️ **不要复用原 `task_id`**：Milvus 按 `task_id` 过滤删除，复用会让「删旧的」和  
「认新的」纠缠不清，而且原任务记录被覆盖后无法溯源。

### 5.2 两条执行路径

**路径 A：轻量重建（文档 / 图片 / 问答对）**

```python
md_file = task_markdown_file(原任务)          # 现成函数，带越界防护 + 约定路径兜底
if md_file is None:
    raise RuntimeError("原始正文已丢失，请重新上传该文件")
markdown = md_file.read_text(encoding="utf-8")

milvus_client.delete_by_task(原任务.task_id)   # 先删（清所有集合）

document_indexer.index_markdown(
    kb_id=task.kb_id, task_id=原任务.task_id,  # ← 注意写回原 task_id
    filename=task.filename, markdown=markdown,
    config=_parse_config(task),                # 分块策略沿用
    embedding_config=embedding_config,         # ← 新模型
    permission=_task_chunk_permission(db, task),
)
```

⚠️ **写入时用原 `task_id`**（不是重建任务的 id）。因为检索侧按 `kb_id` + 权限过滤，  
不依赖 task_id；但删除 / 重投 / 增量更新都按 task_id 定位，必须与原记录保持一致。

**路径 B：完整重建（音视频）**

重新解析 → 拿到 `ParseResult`（含 `audio_segments` / `visual_shots`）→ 删旧 → 按原逻辑写入。

复用 `_parse_document(task, ...)` + `_index_audio_segments` / `_index_video_segments`，  
只是 `embedding_config` 换成新的。

> 代价：会重新调 ASR / 画面理解（**花钱、花时间**）。这是约束 1 的必然结果，  
> 必须在 UI 上告知用户。

### 5.3 分流与就绪校验

```python
from app.services.document_formats import is_audio, is_video

if is_audio(task.filename) or is_video(task.filename):
    ...  # 路径 B
else:
    ...  # 路径 A
```

写入前调 `_vectorization_ready(task, embedding_config)`（现成函数，会按文件类型挑  
`DOCUMENT_` / `AUDIO_` / `VIDEO_INDEX_ENABLED` 那套开关）。为 False 时直接失败并写明原因，  
不要静默跳过 —— 重建的目的就是让数据可检索，跳过了等于没做。

### 5.4 并发与限流

一个库可能有几十上百个文档，一次性全投给 Celery 会打爆向量服务。

- **投递侧**：按 `CELERY` worker 并发自然限流（不在应用层造队列）；
- **大库**：若任务数超过阈值（建议 100），端点返回 202 后由 Celery 分批投递，  
  或直接提示「文档较多，将分 N 批执行」；
- **重复触发保护**：同一 kb 已有 `status in (pending, processing)` 的重建任务时，  
  直接返回 **409**，避免两个批次互相删写。

### 5.5 状态与进度

复用现有机制，无需新增：

- 单任务：`update_progress(db, task, stage=..., progress=..., message=...)`
- 批次聚合：按 `batch_id` 统计 `COUNT(*)` / `SUM(status='success')`，  
  前端轮询拿总体进度（与现有导入批次一致的做法）
- 失败：`mark_failed(db, task, msg)`，错误信息里写清是哪一步失败

### 5.6 收尾：旧集合怎么办

异维度重建后，旧集合（如 `audio_segments`）里可能仍有**其它知识库**的数据  
（别的库还在用旧模型）→ **绝对不能删集合**。

只按 `task_id` 删记录（已做）。若某旧集合已空，可在「系统设置」里提示管理员手动清理，  
或提供一个「清理空集合」的运维入口（低优先级）。

## 6. 改动清单

### 后端

| 文件                                    | 改动                                                                                                                                                                                                  |
| ------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `app/models/import_task.py`           | 新增常量 `TASK_TYPE_REINDEX = "reindex"`（若已有 task_type 常量表则追加）                                                                                                                                          |
| `app/services/import_task_service.py` | 新增 `reindex_knowledge_base(db, kb_id, *, user) -> ReindexPlan`（建任务行）<br />新增 `process_reindex_task(task_id, worker_id)`（Celery 执行体）<br />新增 `_reindex_document(...)` / `_reparse_media(...)` 两个内部分支 |
| `app/tasks/import_tasks.py`           | 新增 `@celery_app.task run_reindex_task(task_id)`（照 `run_import_task` 写）                                                                                                                              |
| `app/api/v1/endpoints/knowledge.py`   | 新增 `POST /{kb_id}/reindex`（权限 + 就绪校验 + 建任务 + 投递，返回 202）<br />新增 `GET /{kb_id}/reindex/status?batch_id=...`（批次进度，可选）                                                                                 |
| `app/schemas/knowledge.py`            | 新增 `ReindexRequest` / `ReindexResponse`                                                                                                                                                             |
| `app/services/knowledge_service.py`   | 改模型时检测：该 kb 已有向量且模型/维度变化 → 在响应里带 `needs_reindex: true`                                                                                                                                              |

**复用（零改动）**：`claim_task` / `update_progress` / `mark_failed` /  
`task_markdown_file` / `_parse_config` / `_task_chunk_permission` / `_vectorization_ready` /  
`resolve_kb_embedding_model` / `config_from_model` / `delete_by_task` / `index_markdown`。

### 前端

| 位置                                                | 改动                                                                  |
| ------------------------------------------------- | ------------------------------------------------------------------- |
| 知识库编辑弹窗（`app/(dashboard)/knowledge/page.tsx`）     | 改向量模型且该库已有文档时，弹确认：「切换向量模型后需重建索引，否则新旧数据无法一起检索」+「立即重建」/「稍后」           |
| 知识库详情页（`app/(dashboard)/knowledge/[id]/page.tsx`） | 新增「重建索引」入口 + 批次进度条 + 完成提示                                           |
| `lib/api.ts`                                      | 新增 `reindexKnowledgeBase(kbId)` / `getReindexStatus(kbId, batchId)` |

## 7. 边界情况

| 情况                                   | 处理                                                      |
| ------------------------------------ | ------------------------------------------------------- |
| `content.md` 丢失（存量任务）                | 路径 A 失败并提示「原始正文已丢失，请重新上传」；`task_markdown_file` 已带约定路径兜底 |
| 重建中又改向量模型                            | 409 拒绝（5.4 的重复触发保护同时覆盖）                                 |
| 重建中用户删除该文档                           | 沿用现有逻辑：`status=processing` 时删除接口返回 409                  |
| 新模型不可用（被停用/删除）                       | 端点提前校验，直接 400，不要建完任务才失败                                 |
| 重建中向量服务挂了                            | 单任务失败，批次里其它任务继续；失败的可单独重投                                |
| 知识库没有任何 success 任务                   | 400「该知识库还没有可重建的文档」                                      |
| 源文件（`source_path`）丢了但 `content.md` 在 | 路径 A 不受影响（只读 content.md）；路径 B 会失败，提示重新上传                |
| 同维度换模型                               | 先删后写，同集合内替换，最终一致                                        |

## 8. 验证方法

1. **单元**：造两个 mock 向量模型（不同维度、同维度各一组），  
   断言 `delete_by_task` 在写入**之前**被调用（顺序断言，这是最容易写错的地方）。
2. **接口**：`TestClient` + 依赖覆盖，断言重建任务行的 `task_type` / `parent_task_id` /  
   `batch_id` 正确，且 409 保护生效。
3. **真机**（关键）：
   - 用 `qwen3.7-text-embedding`（1024）导入一批文档，记录 Milvus 各集合行数；
   - 改绑一个**不同维度**的模型 → 触发重建 → 断言：新集合行数 == 原行数，  
     旧集合里该 kb 的记录清零，**检索能命中**；
   - 再改回原模型 → 再重建 → 检索恢复正常。
4. **回归**：确认未重建的其它知识库数据不受影响（按 `task_id` 删的隔离性）。

## 9. 分期建议

| 期      | 内容                          | 价值                 |
| ------ | --------------------------- | ------------------ |
| **一期** | 路径 A（文档/图片轻量重建）+ 端点 + 改模型提示 | 覆盖绝大多数场景，成本低       |
| **二期** | 路径 B（音视频完整重建）               | 补全类型覆盖，但要接受重新解析的成本 |
| **三期** | 批次进度 UI + 空集合清理             | 体验与运维              |

**一期即可解决核心问题**：绝大多数知识库是文档，而文档的轻量重建既快又不花钱。  
音视频可以先在 UI 上明确提示「音视频资料需重新上传或等待二期支持」，避免用户以为重建了。

## 10. 附：为什么不做「自动重建」

改模型时**自动**触发重建看起来更省事，但不建议：

- 重建要花钱花时间（音视频尤其），用户可能只是想试试别的模型；
- 大库重建可能几十分钟，用户不知情会以为系统卡住；
- 失败时用户不知道原始状态是什么。

**明确的手动触发 + 清晰的提示**，比「偷偷重建」更符合本项目「不埋坑」的一贯风格  
（参考 `_NOT_INDEXED_WARNING` 的做法：宁可明说没向量化，也不让用户以为成功了）。
