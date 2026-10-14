# 知识库权限控制机制分析

> 代码位置：`app/services/permission_service.py`（核心）、`app/models/tenant.py`（模型）、
> `app/api/deps.py`（挂载点）
> 分析时间：2026-09-29

## 一、核心概念：**钥匙包（Key Bundle）**

整个权限体系围绕一个对象转 —— `PermissionContext`（`permission_service.py:42`）：

```python
@dataclass(frozen=True)
class PermissionContext:
    user_id: int
    tenant_id: int
    is_superuser: bool = False
    org_scopes: frozenset[int]     # 用户所属组织（含祖先链）的 id 集合
```

**每个请求解析一次**，然后所有读取路径（MySQL / Milvus / 图谱）都用它做前置过滤。

`deps.py` 把它做成一个 FastAPI 依赖：

```python
PermissionDep = Annotated[PermissionContext, Depends(get_permission_context)]
```

端点只要写上 `ctx: PermissionDep` 就拿到了。

## 二、统一过滤口径（三档可见性）

```
tenant_id == $tenant
  AND (visibility == 'PUBLIC_TENANT'
       OR scope_id IN $org_scopes
       OR owner_id == $user)
```

| 可见性值 | 含义 | 谁能看 |
|---|---|---|
| `PUBLIC_TENANT` | 全校公开 | 同租户所有人 |
| `SCOPE` | 指定组织 | 该组织（含下级）成员 |
| `PRIVATE` | 仅自己 | 所有者本人 |

**注意第一个条件恒为 `tenant_id`** —— 这是**多租户隔离的硬边界**，
任何可见性配置都不能突破它。

## 三、两层权限：读 vs 写

**读权限**由 `visibility` 三档控制（上面那套）。

**写 / 管理权限**由**知识库成员角色**控制（`kb_members` 表）：

| 角色 | 上传文档 / 改抓取配置 / 触发同步 | 改名 / 删除库 / 管理成员 |
|---|---|---|
| `owner`（创建者） | ✅ | ✅ |
| `editor`（成员） | ✅ | ❌ |
| 同租户非成员 | ❌ | ❌ |
| 超级管理员 | ✅ | ✅ |

> ⚠️ **没有「只读成员」这一档**（2026-10-13 移除 `viewer`）。
> **读权限由上面那套可见性三档决定，成员角色只表达写 / 管理权限** —— 原先的
> `viewer` 只带 `kb.read`，而读判定从不查成员表，是个无事可做的冗余角色。
> 收回某人的写权限 = **移除成员**，不要再造「降级为只读」这种与移除等价的中间态。

> ⚠️ **成员必须在可见范围内，否则授权不生效；PRIVATE 库没有成员概念**（2026-10-14）。
> 加成员时会按**目标用户**的钥匙包校验 `can_read_row`，范围外的人直接 400 ——
> 读判定不看成员表、而写接口第一步都是 `_kb_or_404`，给一个看不到这个库的人授写权限
> 也永远用不上。由此推出：**「可见范围」就是协作边界**。PRIVATE 库只有创建者能读，
> 而创建者本来就不需要被添加，所以它自动加不了任何成员 —— 这不是特例规则，
> 是「仅自己可见的库没有协作面」这一语义的自然结果。

`can_write_kb` 与 `can_manage_kb` 是两个独立函数，代码注释点明了意图：

> **editor 只授内容写权限，不给库管理** —— 避免编辑者可删库或安插成员。

**这是个好设计**：把「往库里放东西」和「控制这个库」分开。

## 四、四个值得注意的设计

### ① 组织层级继承

`_load_user_org_scopes()` 不只取用户**直接归属**的组织，还**沿 `parent` 链向上追溯**：

```python
for _ in range(MAX_SCOPE_ANCESTRY):   # 上限 8 层，防环
    parents = ...查 parent_id...
```

**效果**：班级成员自动持有院系钥匙 → 院系资料（`SCOPE` 指到院系）对班级成员可见。
**不用给每个班级成员单独授权。**

`MAX_SCOPE_ANCESTRY = 8` 是防**组织表成环**把递归打死。

### ② 兜底红线：绝不抛 500

```python
def resolve_permission_context(...):
    """解析用户的钥匙包。**任何异常都不外抛**，失败回落最小安全上下文。"""
    try:
        org_scopes = _load_user_org_scopes(db, user_id)
    except Exception:
        log.warning("解析用户组织钥匙失败，按无组织处理：user_id=%s", ...)
```

**方向很重要**：失败时回落到**最小**权限（无组织钥匙），
而不是「给全部」—— **安全侧保守**。

### ③ `X-Tenant-Id` 只是提示，不是权威

```python
"""tenant_hint 是请求头 X-Tenant-Id 的提示值：只在用户未落库租户时参考，
以数据库记录为权威（**防止前端伪造跨租户**）。"""
```

只有用户记录里**没有**租户归属时才用请求头，否则一律以数据库为准。

### ④ 管理员也**不跨租户**

```python
"""超级管理员：本租户内全可见（管理员仍不跨租户，跨租户属于平台运维）"""
```

`is_superuser` 只在本租户内放开可见性，`tenant_ok` 条件依然生效。
**这是很清醒的边界划分** —— 租户是数据主权的边界，不因管理权限而突破。

## 五、三套存储的统一过滤

| 存储 | 过滤方式 | 代码 |
|---|---|---|
| **MySQL** | `kb_read_conditions()` 返回 SQLAlchemy 条件列表 | `permission_service.py:54` |
| **Milvus** | `milvus_prefilter()` 拼表达式字符串 | `permission_service.py:112` |
| **图谱** | ⚠️ 见下节 | `knowledge_graph/store.py` |

**Milvus 那条有个安全细节**：

```python
"""表达式里的值全部来自 int()/白名单校验后的字段，**无注入面**。"""
tenant_part = f"tenant_id == {int(self.tenant_id)}"
scopes = sorted(int(s) for s in self.org_scopes)
```

因为是**拼字符串**（Milvus 的表达式的语法要求），所以每个值都强制 `int()` ——
避免注入。这是拼表达式时容易被忽略的地方。

**另外还有单行判定**：`can_read_row()` 用于详情接口（已经在手的对象，不再进 SQL），
`can_manage_row()` 用于编辑/删除。**两套口径要保持一致** —— 这是容易出 bug 的地方。

## 六、⚠️ 一个需要留意的边界：图谱侧只隔离了租户

**实测**：`knowledge_graph/store.py` 的读取路径**只过滤 `tenant_id`**：

```python
def all_nodes(self, *, tenant_id=None, ...):
    where = ["n.tenant_id = $t"] if tenant_id is not None else []
```

```python
def all_rels(self, *, tenant_id=None, ...):
    where = "WHERE r.tenant_id = $t" if tenant_id is not None else ""
```

文件头的说明也是这么写的：

> **租户隔离**：节点/关系都带 tenant_id 属性；所有读取路径强制过滤。

**也就是说**：图谱里**没有** `visibility` / `owner_id` / `scope_id` 这三个字段，
也没有对应的过滤。

**含义**：一份 `PRIVATE` 的知识库，它抽出来的知识点在**图谱侧对同租户所有人可见**
（前提是通过图谱接口能读到 —— 比如 `gap-analysis` 是按 `course_names` 查的，
不带 `kb_id`，所以是**租户范围**的查询）。

**这是设计取舍还是遗漏，需要产品侧确认**：

- 如果是**有意**的（图谱定位为「全校知识资产」，不继承文档的可见性）→
  建议在文档和接口说明里**明确写出来**，避免使用者误以为图谱也受可见性约束
- 如果是**遗漏** → 需要给图节点加 `owner_id` / `scope_id` / `visibility`，
  并把 `milvus_prefilter()` 那套口径复用到 Cypher 里

**对比**：Milvus 侧是**完整的**（租户 + 可见性三档）；
MySQL 侧也是完整的；**只有图谱侧是租户级**。

## 七、存量数据的兼容处理

```python
"""存量数据的 tenant_id / visibility 为 NULL 时按「默认租户 + 公开」处理
（与迁移脚本的回填语义一致），保证旧数据升级后照常可查。"""
```

- `tenant_id IS NULL` → 视为默认租户（`DEFAULT_TENANT_ID = 1`）
- `visibility IS NULL` → 视为 `PUBLIC_TENANT`
- **认不出的可见性值** → 也按公开处理

**方向**：**宁可多显示，也不让存量数据不可查** ——
和前面「解析失败回落最小权限」的方向**相反**，但**合理**：
前者是「新数据的访问控制」（保守），后者是「旧数据的可用性」（宽松）。

**这个区别值得注意**：**权限失败要保守，兼容性兜底要宽松** —— 两者不能搞反。

## 八、一张图看全貌

```
请求
  ↓
get_permission_context(deps.py)
  ├─ 取当前用户（认证）
  ├─ resolve_permission_context()      ← 任何异常都不抛
  │    ├─ tenant_id（数据库权威，X-Tenant-Id 仅提示）
  │    ├─ is_superuser
  │    └─ org_scopes = 直接组织 + 祖先链（≤8 层）
  ↓
PermissionContext（钥匙包）
  ├─→ MySQL：kb_read_conditions()      → WHERE 条件
  ├─→ Milvus：milvus_prefilter()       → 表达式字符串（值全 int()）
  └─→ 图谱：⚠️ 只用 ctx.tenant_id      → 无可见性过滤
  ↓
写权限（另走一套）
  ├─ can_write_kb()   → owner / editor / superuser
  └─ can_manage_kb()  → owner / superuser（editor 不给）
```

## 九、总结

**做得好的地方**：

1. **统一入口** —— 一个 `PermissionContext` 管三套存储，口径一致
2. **组织层级继承** —— 不用给每个成员单独授权
3. **读写分离** —— editor 不能删库，权限粒度合理
4. **兜底方向正确** —— 解析失败回落最小权限，不抛 500
5. **管理员不跨租户** —— 租户边界不因管理权限突破
6. **Milvus 表达式强制 int()** —— 拼字符串时的注入防护

**需要留意的**：

1. **图谱侧只隔离租户，没有可见性过滤** —— 见第六节，需产品侧确认是否有意为之
2. **`can_read_row` 与 `kb_read_conditions` 两套口径** —— 逻辑重复，改一处容易漏另一处
3. **组织环只靠 `MAX_SCOPE_ANCESTRY = 8` 兜底** —— 没有真正的环检测
