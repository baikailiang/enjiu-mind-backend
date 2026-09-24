# 多租户与组织层级权限控制（B 端隔离）

三维隔离元数据 + 钥匙包 + 前置拦截的完整实现。**零破坏落地**：所有新列可空、
读取侧对 NULL 有兜底（默认租户 + 公开），未跑完迁移前系统按旧行为运行。

## 架构

```
用户请求 → get_permission_context（deps）
             ├─ user.tenant_id（无 → 默认租户 1；X-Tenant-Id 仅提示值，防伪造）
             ├─ 组织钥匙包 = 直接归属 + parent 链祖先（院系下的班级自动持有院系钥匙）
             └─ PermissionContext{tenant_id, user_id, org_scopes, is_superuser}

写入打标（同源一份标签）：
  上传/建库 → knowledge_import_tasks / knowledge_bases 落 tenant/owner/scope/visibility
  向量切片 → milvus build_row(permission=…) → tenant_id/owner_id/scope_id/visibility
  图谱     → DocumentGraph.permission → 节点与边全部继承

读取前置拦截（Pre-filtering，先剪后算）：
  Milvus   → tenant_id == T AND (visibility=="PUBLIC_TENANT" OR scope_id IN keys OR owner_id == U)
  图谱     → GraphFilter：边与两端节点在 WHERE/遍历阶段剪枝（边剪掉后端点不返回）
  管理接口 → kb_read_conditions（SQL）/ _kb_or_404 / _task_or_404（不可见一律 404 防存在性泄露）
  RAG 问答 → retrieve_hits(permission=ctx.milvus_prefilter())
```

可见性三档：`PUBLIC_TENANT`（全校公开）/ `SCOPE`（组织范围）/ `PRIVATE`（仅所有者）。
范围层级：`org_units`（college/department/class/team，parent_id 多级继承）。

## 零破坏与兜底

| 场景 | 兜底行为 |
| --- | --- |
| 存量关系库数据（标签 NULL） | 读取侧按「默认租户 + 公开」放行；迁移 0021 直接回填 |
| 未迁移的 Milvus 旧集合 | 检测字段缺失 → 写入剥离权限字段、检索不注入过滤（= 升级前行为）+ warning |
| 旧 SQLite 图谱库 | 打开时自动 ALTER TABLE 补列，DEFAULT 即回填公开标签 |
| 权限上下文解析失败 | 回落「默认租户 + 空组织 + 本人」最小安全上下文，绝不 500 |
| kb 已删/脏数据的任务 | 媒体端点按任务自身标签判定，NULL 按公开 |
| 前端传 X-Tenant-Id 伪造 | 仅当用户无落库租户时作提示，权威值以 DB 为准 |

## 存量迁移（部署步骤）

```bash
# 1. 关系库（幂等，含默认租户创建与 NULL 回填）
alembic upgrade head        # → 0021_multi_tenant_permissions

# 2. 向量库（重建 schema + 向量原样搬运，无需重新 embedding；幂等）
python scripts/migrate_milvus_permissions.py --dry-run   # 先看计划
python scripts/migrate_milvus_permissions.py             # 执行
#   可选 --owner-map task2owner.json 按人回填存量任务归属

# 3. 图谱库：无需脚本（SQLite 打开自动补列；Neo4j 属性随写随带）
```

## 自动化测试（tests/test_tenant_permissions.py，31 个）

**租户隔离**：跨租户库列表不可见（`test_tenant1_user_sees_only_tenant1_visible_kbs`）、
跨租户详情 404、超级管理员不跨租户（`test_cross_tenant_never_visible`）。

**租户内多角色隔离**：可见性矩阵（PUBLIC/SCOPE/PRIVATE × 普通成员/组织成员/所有者/
管理员，`TestCanReadRow`）、祖先链钥匙（班级成员读院系资料）、owner/管理员才可编辑
（他人公开库 PUT 403、不可见库 404）、任务级 PRIVATE 标签落库。

**检索与图谱**：Milvus 前置过滤表达式拼接（`TestMilvusPermissionFields`）、
图谱打标写入 + 剪枝（公开/SCOPE/私有/跨租户四态，边剪掉后节点不泄露）、
kb 图谱查询注入钥匙包。

**存量兼容**：NULL 标签回退公开（`test_legacy_null_labels_fallback_public`）、
旧 SQLite 图谱库自动补列后照常可读（`test_legacy_sqlite_library_auto_backfilled`）、
未迁移 Milvus 集合双模式（写入剥离 + 检索降级，见 milvus_client 单测）、
解析失败不抛 500（`test_broken_db_never_raises`）。

## 手工验收清单

1. **租户隔离**：用户 A（租户 1）与用户 B（租户 2）各自登录——
   - [ ] 知识库列表互不可见对方的库；直连对方库 id 详情 404
   - [ ] 智能问答 A 检索不到 B 上传的内容（Milvus 迁移完成后验证）
   - [ ] 图谱调试接口 `/graph/mock/nodes` 只返回本租户节点
2. **租户内角色**：同租户三名用户（无组织成员 / 班级成员 / 管理员）——
   - [ ] 上传选「仅自己」的文档，他人列表与问答均不可见
   - [ ] 上传选「指定组织=2301班」，班级成员可见可检索，无钥匙成员不可见
   - [ ] 他人公开库：卡片无「仅自己/组织内」徽标、编辑删除按钮禁用并提示
3. **存量兼容**——
   - [ ] 迁移后老文档照常可检索可问答；未跑 Milvus 迁移时全功能照常（日志出现
     “尚未迁移到权限 schema” warning）
   - [ ] 老知识库（回填为 PUBLIC_TENANT）全员可见
   - [ ] 停掉 MySQL 重启：权限解析走兜底，服务不 500

## 管理接口（超级管理员）

`POST /org/tenants`、`GET /org/tenants`、`POST /org/units`、`POST /org/members`、
`DELETE /org/members`、`POST /org/users/tenant`；全员可用：`GET /org/context`（钥匙包）、
`GET /org/units`（组织候选）。前端在 auth-guard 挂载时预热钥匙包
（`lib/org-context.ts`），请求自动携带 `X-Tenant-Id` 提示头。


---

## 2026-09 安全审计与加固（第二轮）

### 审计发现与处置

| # | 发现 | 风险 | 处置 |
| --- | --- | --- | --- |
| 1 | url-sources 全系列 9 端点（改配置/触发同步/读页面快照）无租户校验 | 高（IDOR） | 已修复：读走 `_kb_or_404`，写走 `_source_or_404(require_manage)` |
| 2 | `/import-batches/{batch_id}` 无租户校验（进度与错误信息泄露） | 中 | 已修复 |
| 3 | `/stats` 全局统计跨租户汇总 | 中 | 已修复：`get_stats(extra_conditions=钥匙包)` |
| 4 | 上传接口只查可见不查可写（公开库=任何人可写） | 中 | 已修复：`can_write_kb`（owner/editor/超管） |
| 5 | workflow 知识检索执行器无租户过滤（跨租户向量召回旁路） | 高 | 已修复：按 kb 归属租户注入 Milvus pre-filter |
| 6 | 租户内无角色分层 | 中 | 新增 `kb_members`（editor=内容写 / viewer=只读；库管理仍限 owner/超管，editor 不能删库/安插成员） |
| 7 | pymilvus Hit 对象导致 search 输出字段全丢（生产 RAG 检索存量 bug） | 高 | 已修复：`_hit_get` 三形态收口 |
| 8 | Neo4j `dict(Relationship)` 崩溃 + Neo4j 路径漏调权限打标（边落默认租户） | 高 | 已修复：`_as_props` 收口 + `DocumentGraph.__post_init__` 构造即打标 |
| 9 | 模型中心写接口仅要求登录 | 低 | 保持现状（产品决策项；API Key 脱敏只进不出已验证） |
| 10 | 文件未按租户前缀分桶 | 低 | 保持现状（端点权限 + 受控目录双重防线；改路径破坏存量） |

### 角色模型（库级）

| 操作 | viewer | editor | owner | 超管 |
| --- | --- | --- | --- | --- |
| 读库/检索/问答/看任务 | ✓ | ✓ | ✓ | ✓ |
| 上传文档 / 改抓取配置 / 触发同步 | ✗ 403 | ✓ | ✓ | ✓ |
| 改名 / 删除库 / 成员管理 | ✗ 403 | ✗ 403 | ✓ | ✓ |

管理端点：`GET|POST /knowledge/{kb}/members`、`DELETE /knowledge/{kb}/members/{uid}`
（仅 owner/超管；跨租户用户不能加为成员）。迁移 `0022_kb_members`。

### 越权测试（第二阶段四类）

- **水平越权**（`tests/test_tenant_security_audit.py`，12 个）：Tenant B 按 id
  摸 A 的库/url-source/批次 → 全 404；角色矩阵（viewer 上传 403 / editor 202 /
  非成员同租户 403 / editor 不能删库与管成员）。
- **RAG 向量污染**（`tests/test_milvus_tenant_isolation.py`，4 个，**真实
  Milvus 106.75.245.188:19530**，独立测试集合测完即删）：A 写入敏感文本，B 用
  A 的原始向量检索（物理最相似）也不召回；PRIVATE/SCOPE 剪枝；维护视角兼容。
- **图谱泄露**（`tests/test_neo4j_tenant_isolation.py`，3 个，**真实 Neo4j
  bolt://106.75.245.188:7687**，按 task_id 写入/清理）：B 查询剪掉 A 的节点与
  边；直拿 A 的 task_id（IDOR）一无所获；存量 NULL 属性按公开可读。
- 服务不可达时真实实例测试自动 skip，不阻塞离线回归。

### 端到端回归（第四阶段）

全量 464 通过 / 2 失败（`test_qa_document` 的 `_FakeMilvus` 假客户端签名过期，
历次改动前即存在的存量问题，与本轮无关）。核心流水线零改动：解析器、Embedding
配置、Prompt 模板、LLM 总结、图谱抽取 Prompt 均未触碰；权限全部以「可选参数 +
端点守卫」叠加。
