# 权限元数据管理：现状盘点与通用化设计方案

> 任务性质：**纯分析，不做任何修改**
> 分析时间：2026-09-29

## 一、现状盘点

### ✅ 已经有的

**后端 API**（三组，分散在三个文件里）：

| 分组 | 端点 | 文件 |
|---|---|---|
| **组织** | `GET /org/context`（当前钥匙包）<br>`GET /org/units`（组织列表）<br>`POST /org/units`（建组织）<br>`POST /org/members`（加入组织）<br>`DELETE /org/members`（移出组织）<br>`POST /org/users/tenant`（分配租户） | `endpoints/org.py` |
| **知识库成员** | `list_kb_members` / `add_kb_member` / `remove_kb_member` | `endpoints/knowledge.py:1671+` |
| **租户成员** | `GET/POST /workflows/tenant/members`<br>`DELETE /workflows/tenant/members/{user_id}` | `endpoints/workflows.py:86+` |

**数据模型**（`models/tenant.py`）：

```
Tenant          租户
OrgUnit         组织（树形，parent_id）
UserOrgUnit     用户 ∈ 组织
KbMember        用户 ∈ 知识库（role: editor / viewer）
```

**运行时权限判定**：`permission_service.py`（上一轮分析过）—— 成熟、有兜底、三套存储统一。

### ❌ 缺的

| 缺什么 | 影响 |
|---|---|
| **前端完全没有成员管理界面** | `lib/api.ts` 里连 `members` 都没有 —— **后端 API 没人调用**，等于没上线 |
| **没有角色定义表** | 角色是**代码里写死的两个字符串**（`editor`/`viewer`），加一个角色要改代码 |
| **没有权限目录（Permission Catalog）** | 「editor 能干什么」散落在 `can_write_kb` / `can_manage_kb` 两个函数里，**没有单一出处** |
| **没有自定义角色** | 无法表达「只能上传不能删除」这类细分需求 |
| **没有授权记录的审计** | 谁在什么时候给了谁什么权限，查不到 |
| **`scope_type` 取值写死** | `college` / `department` / `class` / `team` —— **学校味** |

## 二、现在这套「学校味」具体在哪

不是架构问题，是**命名和取值**问题：

| 位置 | 现在的写法 | 问题 |
|---|---|---|
| `visibility_choices()` | 「**全校**公开」 | 企业场景应该叫「组织内公开」 |
| `scope_type` 取值 | `college` / `department` / `class` / `team` | 企业要的是 `company` / `division` / `team` / `project` |
| 图谱节点 | `ProgramMajor`（**专业**） | 企业里对应的是「部门/产品线」 |
| 关系命名 | `HAS_COURSE`（专业→课程） | 企业里是「部门→制度」 |

**好消息**：底层结构（`Tenant` → `OrgUnit` 树 → 用户）**本身是通用的** ✓ ——
租户/组织/成员这套在任何组织形态下都成立。**要改的是标签和取值，不是结构。**

## 三、通用化设计

### 核心模型：主体 · 资源 · 动作 · 角色 · 授权

这是标准的 RBAC + 资源范围授权，**与行业无关**：

```
主体 Subject          谁      用户 / 组织（含下级） / 组
资源 Resource         对什么   知识库 / 文档 / 模型 / 工作流 / 图谱
动作 Action           做什么   read / write / manage / delete / share
角色 Role             权限集合  内置 + 自定义
授权 Grant            主体 × 角色 × 资源范围
```

### 数据模型设计

```sql
-- ① 权限目录：系统里一共有哪些权限（单一出处）
CREATE TABLE permissions (
    code        VARCHAR(64) PRIMARY KEY,   -- 如 kb.document.upload
    resource    VARCHAR(32) NOT NULL,      -- kb / document / model / workflow / graph
    action      VARCHAR(32) NOT NULL,      -- read / write / manage / delete / share
    description VARCHAR(255) NOT NULL,
    -- 权限是否支持「按范围授予」（有些权限是全局的，如「建租户」）
    scoped      BOOLEAN NOT NULL DEFAULT TRUE
);

-- ② 角色：权限的集合。tenant_id 为 NULL 表示系统内置角色
CREATE TABLE roles (
    id          BIGINT PRIMARY KEY AUTO_INCREMENT,
    tenant_id   BIGINT NULL,               -- NULL = 内置，非 NULL = 该租户自定义
    code        VARCHAR(64) NOT NULL,      -- owner / editor / viewer / 自定义
    name        VARCHAR(64) NOT NULL,
    description VARCHAR(255) NOT NULL DEFAULT '',
    is_builtin  BOOLEAN NOT NULL DEFAULT FALSE,
    UNIQUE KEY uk_role (tenant_id, code)
);

-- ③ 角色有哪些权限
CREATE TABLE role_permissions (
    role_id         BIGINT NOT NULL,
    permission_code VARCHAR(64) NOT NULL,
    PRIMARY KEY (role_id, permission_code)
);

-- ④ 授权：谁 · 在哪个资源范围 · 担任什么角色
CREATE TABLE grants (
    id          BIGINT PRIMARY KEY AUTO_INCREMENT,
    tenant_id   BIGINT NOT NULL,
    subject_type VARCHAR(16) NOT NULL,     -- user / org / group
    subject_id  BIGINT NOT NULL,           -- 用户 id / 组织 id / 组 id
    resource_type VARCHAR(32) NOT NULL,    -- kb / workflow / ...
    resource_id BIGINT NULL,               -- NULL = 全租户范围
    role_id     BIGINT NOT NULL,
    granted_by  BIGINT NOT NULL,           -- 谁授的（审计）
    granted_at  DATETIME NOT NULL,
    expires_at  DATETIME NULL,             -- 支持临时授权
    UNIQUE KEY uk_grant (subject_type, subject_id, resource_type, resource_id, role_id)
);

-- ⑤ 审计日志：所有权限变更都留痕
CREATE TABLE permission_audit (
    id          BIGINT PRIMARY KEY AUTO_INCREMENT,
    tenant_id   BIGINT NOT NULL,
    actor_id    BIGINT NOT NULL,           -- 操作者
    action      VARCHAR(32) NOT NULL,      -- grant / revoke / create_role / ...
    target      VARCHAR(255) NOT NULL,     -- 被操作对象
    detail      JSON NOT NULL,
    created_at  DATETIME NOT NULL
);
```

### 内置角色（跨行业通用）

| 角色 | 权限 |
|---|---|
| `owner` | 该资源的一切（含删除、授权） |
| `editor` | 内容读写（**不含**删除资源、不含授权） |
| `viewer` | 只读 |
| `auditor` | 只读 + 看审计日志 |

**这套角色名与行业无关** —— 学校、企业、医院都一样用。
现在的 `editor` / `viewer` **可以直接映射过来**，不用改数据。

### 权限判定的改造：从「函数」到「查目录」

**现在**（写死在函数里）：

```python
def can_write_kb(db, kb, ctx):
    if ctx.is_superuser or kb.owner_id == ctx.user_id:
        return True
    return kb_write_role(db, kb.id, ctx.user_id) == KB_ROLE_EDITOR
```

**通用化后**：

```python
def has_permission(db, ctx, *, resource_type, resource_id, action) -> bool:
    """统一的权限判定入口。"""
    # 1. 超级管理员
    # 2. 资源所有者
    # 3. 查 grants：主体（用户 / 其组织及祖先）在资源或其上级范围内，是否有
    #    包含该 action 的角色
```

**好处**：
- 「editor 能干什么」有**单一出处**（`role_permissions` 表），改一处全局生效
- 加一个新资源类型（比如「工作流」）不用写新函数
- 支持**自定义角色**（租户自己组合权限）

## 四、与现有代码的关系（哪些复用、哪些迁移）

| 现有 | 处理方式 |
|---|---|
| `Tenant` / `OrgUnit` / `UserOrgUnit` | ✅ **完全复用** —— 结构本身通用 |
| `permission_service.PermissionContext` | ✅ **保留**（钥匙包仍需要），内部改为查 `grants` |
| `visibility` 三档 | ✅ **保留** —— 它是「资源的默认可见性」，与授权体系互补，不冲突 |
| `KbMember`（editor/viewer） | 🔄 **迁移成 `grants` 的一行**（subject=user, resource=kb, role=editor）<br>迁移脚本：读 `kb_members` → 写 `grants`，保留旧表一段时间做双写 |
| `can_write_kb` / `can_manage_kb` | 🔄 **改为调 `has_permission(...)`**，逻辑等价 |
| `visibility_choices()` 的「全校公开」 | 📝 **改文案**（「组织内公开」）—— 建议文案进配置 |
| `scope_type` 的 `college/...` | 📝 **改为配置项** `ORG_UNIT_TYPES`，默认给一套通用的 |

**关键：不需要推倒重来。** `OrgUnit` 树、`Tenant`、钥匙包、三套存储的过滤口径
**全部保留** —— 要加的是「角色定义 + 授权记录 + 统一判定入口」这一层。

## 五、前端要补什么

**现在前端完全空白** —— 后端 API 没人调用。要补三个界面：

| 界面 | 位置 | 内容 |
|---|---|---|
| **成员管理** | 知识库详情 → 成员 | 成员列表 + 加人 + 改角色 + 移除 |
| **组织管理** | 系统设置 → 组织 | 组织树 + 拖拽调整层级 + 成员归属 |
| **角色管理** | 系统设置 → 角色 | 角色列表 + 权限勾选矩阵（内置角色只读） |

**建议优先级**：成员管理 > 组织管理 > 角色管理。
前两个是「现在就该有的」，第三个是「要自定义角色时才需要」。

## 六、迁移路径（建议分四步）

**第 1 步：前端补成员管理界面**（不动后端）
把已有的 `list_kb_members` / `add_kb_member` / `remove_kb_member` 接上。
**这一步投入产出比最高** —— API 都是现成的，只是没人用。

**第 2 步：把角色从代码搬进数据库**
建 `permissions` / `roles` / `role_permissions` 三张表，
把现在写死的 `editor` / `viewer` 定义灌进去（内置角色，`tenant_id = NULL`）。
`can_write_kb` 改为查表 —— **行为完全等价**，但「editor 能干什么」有了单一出处。

**第 3 步：引入 `grants`，迁移 `KbMember`**
建 `grants` 表，写迁移脚本把 `kb_members` 转过去（双写一段时间）。
之后 `PermissionContext` 内部改为查 `grants`。

**第 4 步：通用化命名 + 自定义角色**
- 文案与 `scope_type` 取值进配置
- 开放自定义角色（租户在 `roles` 里加自己的行）
- 补 `permission_audit` 的写入与查看

## 七、几个必须提醒的取舍

**① 不要为了通用而过度设计**
「主体 × 资源 × 动作」这套很标准，但**别一上来就支持 ABAC（属性策略）** ——
RBAC + 资源范围已经覆盖 95% 的场景，属性策略的复杂度会拖垮维护。

**② `visibility` 与 `grants` 是两套机制，别混**
- `visibility` = 资源的**默认可见性**（创建时定，影响所有人）
- `grants` = **额外授权**（把权限给特定主体）

两者是**互补**的：`visibility` 决定「基线」，`grants` 决定「例外」。
判定时**先看 visibility，再看 grants** —— 别把两者塞进同一张表。

**③ 组织层级继承要保留**
现在的 `_load_user_org_scopes` 沿 parent 链向上追溯（≤8 层）是个好设计，
通用化后**必须保留** —— 否则「给院系授权、班级成员自动可见」就没了。
`grants` 查询时要一并带上用户的所有组织（含祖先）。

**④ 图谱侧的可见性缺口要先决定**
上一轮分析发现：图谱只隔离租户、没有可见性过滤。
**做通用化之前应该先决定这个是有意还是遗漏** —— 否则新加的权限体系
在图谱侧仍然是「半套」，会更难解释。

**⑤ 审计日志别省**
权限变更**必须留痕**（谁在什么时候给了谁什么权限）。
这是出了安全问题后唯一能追溯的东西，成本很低。

## 八、一句话总结

**已有的**：租户 / 组织树 / 成员关系的**结构是通用的**，后端 API 也有三组，
但**前端完全没接**，而且**角色是写死在代码里的两个字符串**。

**要加的**：`permissions`（权限目录）+ `roles`（角色）+ `role_permissions`（角色权限）
+ `grants`（授权）+ `permission_audit`（审计）—— **五张表 + 一个统一判定入口**。

**不需要动的**：`Tenant` / `OrgUnit` / `UserOrgUnit` / 钥匙包 / 三套存储的过滤口径。

**最高性价比的第一步**：**把前端成员管理界面补上** —— API 都是现成的，
投入最小，立刻让权限体系「看得见、能操作」。

## 九、实现进度（2026-09-29 更新）

上面是**设计时的分析**，下面记录实际落地情况 —— 免得后来的人照着「现在前端完全空白」
去重复造轮子。

### 后端

| 表 / 能力 | 状态 | 迁移 |
|---|---|---|
| `permissions` / `roles` / `role_permissions` | ✅ 已建并灌入 3 个内置角色 | `0024_permission_catalog` |
| `grants`（授权）+ `KbMember` 双写 | ✅ 读写侧已 union | `0025_grants` |
| `permission_audit` | ✅ 写入 + 查询端点 | `0026_permission_audit` |
| `scope_type` 可配置 | ✅ `SCOPE_TYPE_VALUES` 由配置派生 | — |
| **用户创建** | ✅ `POST /users`（管理员） | — |

### 前端（全部挂在「系统设置」页，仅超管可见）

| 界面 | 组件 | 说明 |
|---|---|---|
| **用户管理** | `components/settings/user-management.tsx` | 建人 / 停用 / 超管开关 / 重置密码 / 改归属租户 |
| 组织管理 | `components/settings/org-management.tsx` | 组织树 + 成员归属 |
| 角色管理 | `components/settings/role-management.tsx` | 角色列表 + 权限勾选矩阵 |
| 权限变更记录 | `components/settings/permission-audit.tsx` | 审计列表 + 动作筛选 + 分页 |
| 知识库成员 | `components/knowledge/kb-member-dialog.tsx` | 成员列表 + 加人 + 改角色 + 移除 |

### 补上的一个关键缺口：人从哪来

设计时漏想了一件事 —— **`users` 表里没人**。项目没有任何自注册入口，
初始化脚本只建 `admin` 一个；而所有成员管理的选人下拉，候选人来自
**本租户成员**。所以「成员管理」做完也是空的：**没有可加的人**。

现在补了 `POST /users` + 用户管理界面。约定：

- 建人时若给了 `tenant_id`，**同时写 `users.tenant_id` 与 `wf_tenant_members`**。
  这两套记录分别被「后端权限判定」和「前端选人下拉」读取，
  只写一边会出现「界面选不到人」或「选到了却被后端拒绝」。
- **不提供删除用户**：`kb_members` / `grants` / `user_org_units` 都按 user_id 引用，
  物理删人会留下悬空记录。停用走 `is_active=false`。
- 建人 / 改人写 `permission_audit`；审计里**只记变更字段名，不落密码明文**。
- 防自锁：拒绝「停用自己」和「取消自己的超管」——
  拦住之后「至少还有一个超管」这条不变量天然成立。

### 仍然没做的

- **图谱侧的可见性过滤**（见七④）。仍只隔离租户，等产品决策。
- `Student` / `CompetencyBaseline` 两张表声明了但没有任何写入路径。
