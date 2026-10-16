# 技能包（Skill Packs）设计方案

> 状态：设计稿，未实施
> 定位：**技能包 = 一个符合 Agent Skills 开放标准的文件夹**（`SKILL.md` + 可选 `scripts/` `references/` `assets/`）。
> 本平台把它当一等公民：**能导入（zip / git / 市场）、能自建、能启用、能被工作流与 Agent 消费。**
> 范围：前端「技能」页的技能包标签 + 后端技能包管理（含导入与自建；**不含 Agent 本体**）。

---

## 1. 要解决的问题

平台现在有两块"能力"的底座，但缺中间层：

| 已有 | 是什么 | 缺什么 |
|---|---|---|
| 工具注册表（`tools` 表，MCP 已接入） | 一堆**动作**（`search_web`…） | 模型知道"我有什么工具"，但不知道"这类活该怎么干" |
| 知识库（RAG） | 一堆**资料** | 同上 |

业界已经形成了事实标准：**Agent Skills**（Anthropic 2025-12-18 发布为开放标准，`agentskills.io`），
被 30+ 工具采用（Claude Code、Codex、Cursor、VS Code/Copilot、Gemini CLI…），生态有数万个现成技能。

它的核心是「**技能 = 一个文件夹**」：

- 天然**可下载、可拷贝、可分享**（从 GitHub 拷一个目录就能用）；
- 用**渐进式披露**控制上下文成本（见第 10 节）；
- 用 `allowed-tools` 声明它能用哪些工具。

本方案把技能包做成平台的一等公民，与 MCP **互补**：
**MCP 回答"能访问什么"，技能包回答"该怎么干"。**

---

## 2. 已定决策（硬约束，不再讨论）

| # | 决策 | 在设计里的落点 |
|---|---|---|
| ① | **自建技能也存成标准 SKILL.md 包** | 只有一种格式：界面里写说明书 → 保存时生成标准 `SKILL.md` 包，与导入的包**完全同构** |
| ② | **脚本默认关，管理员按技能逐个开** | `skill_packs.scripts_enabled` 默认 `false`；**页面上逐个技能开**（见第 11 节） |
| ③ | **支持上传 zip / 填 git 地址 / 接 skills.sh 市场** | 三种来源汇入**同一条导入管道**（见第 8 节） |
| ④ | **命名叫「技能包」** | 导航、页面、文档统一用"技能包"，与知识图谱的"岗位技能"严格区分（见第 3 节） |

---

## 3. 概念边界（先分清，否则会乱）

| 概念 | 是什么 | 例子 | 现状 |
|---|---|---|---|
| **工具** | 一个**动作** | `search_web`（MCP 接来的） | ✅ 已有 |
| **知识库** | 一堆**资料** | 「软件工程 2026 春」 | ✅ 已有 |
| **技能包** | 一套**做法**（说明书 + 附件 + 可选脚本） | 「课程大纲生成」 | ❌ 本方案 |
| **智能体** | 干活的**人**（装配若干技能包） | — | ❌ 后续 |

> ⚠️ **术语撞名提醒**：`docs/knowledge-graph-*.md` 里的「技能」指**岗位技能**
> （`RequiredSkill` / `IndustrySkillConcept`），与本文的「技能包」**完全无关**。
> 界面与文档统一用「技能包」，避免同事检索"技能"时串线。

**与工作流的分工**：技能包是"**轻**"的做法（说明书 + 工具 + 资料）；
重编排（多分支、循环、子图）仍归工作流。**不要**把技能包做成第二个工作流编辑器。

---

## 4. 标准结构（照抄 Agent Skills，不自己发明）

```
course-outline/            ← 目录名必须 == SKILL.md 里的 name
├── SKILL.md               ← 必需：frontmatter + 说明正文
├── scripts/               ← 可选：可执行脚本（默认关，管理员逐技能开）
├── references/            ← 可选：详细文档（模型用到才读）
└── assets/                ← 可选：模板 / 图片 / 表格
```

`SKILL.md` 结构：

```markdown
---
name: course-outline                     # 必填
description: 把教材或知识点整理成课程大纲，输出周次/主题/实训/考核四列表格。当用户要求生成或调整课程大纲时使用。   # 必填
license: Apache-2.0                      # 可选
compatibility: 需要联网检索                 # 可选，≤500 字符
metadata:                                # 可选，自定义键值
  author: example-org
  version: "1.0"
allowed-tools: 生产环境MCP__search_web     # 可选（实验性）：预授权工具，限制破坏面
---

# 课程大纲生成
## 步骤
1. 先检索该课程的岗位技能要求
2. 按「周次 / 主题 / 实训 / 考核」四列输出表格
3. 需要查证行业标准时，调用 search_web
```

---

## 5. 校验规则（导入时逐条卡）

| 字段 | 规则 | 不满足时 |
|---|---|---|
| `SKILL.md` 是否存在 | 包根目录必须有 | **拒绝导入** |
| `name` | 必填；≤64 字符；只能小写字母/数字/连字符；不能首尾或连续连字符；**必须等于目录名** | **拒绝导入** |
| `description` | 必填；≤1024 字符；非空 | **拒绝导入**（并提示"必须写清做什么 + 什么时候用"） |
| `license` / `compatibility` / `metadata` | 可选，**原样保留** | 只警告 |
| `allowed-tools` | 可选；若填了，逐个**校验引用的工具在本租户的工具注册表里存在且生效** | 警告（不阻断），详情页标红 |
| 单个文件大小 / 包总大小 | 设上限（如单文件 10MB、整包 50MB） | **拒绝导入** |

---

## 6. 存储：文件为正本，数据库只做索引

| 存什么 | 存哪 |
|---|---|
| 技能包**本体**（`SKILL.md` + 附件） | **对象存储**（项目已有 MinIO/S3 适配器 `app/services/storage/minio_s3`），路径：`skills/{tenant_id}/{skill_key}/{version}/...` |
| 元数据、索引、状态、开关 | 数据库 |

**为什么**：这样"从 GitHub 拷一个目录"与"在界面里自己写一个"**产出物完全一样**，
导出时天然就是标准包（别的 Agent Skills 工具可直接用），不必维护两套读写逻辑。

---

## 7. 数据模型（3 张表）

沿用项目约定：**不开 DDL 外键**（逻辑外键）、`tenant_id` 可空带索引、`created_at/updated_at` 用 `server_default=func.now()`。

> ⚠️ **MySQL 8 注意**：TEXT 列**不能写 `server_default`**（严格模式会报
> `TEXT column can't have a default value`，迁移直接失败）。默认值交给 ORM 的 `default=`。

### `skill_packs`（主表）

| 字段 | 类型 | 说明 |
|---|---|---|
| id | PK | |
| tenant_id | int, indexed | 租户隔离 |
| name | varchar(64) | **= 包目录名**，同租户唯一 |
| display_name | varchar(100) | 界面显示名（可中文） |
| description | text | 取自 `SKILL.md` frontmatter（≤1024） |
| version | varchar(32) | 平台自己补的版本号（标准没定义） |
| source_type | varchar(16) | `builtin` / `zip` / `git` / `market` / `authored` |
| source_url | varchar(500) | git 地址或市场来源，便于"检查更新" |
| storage_prefix | varchar(500) | 对象存储路径前缀 |
| license / compatibility | varchar(500) | 原样保留 |
| allowed_tools | text | 原样保留（JSON 或空格串） |
| **scripts_enabled** | bool, default **false** | **决策 ② 的落点**：脚本总开关 |
| status | varchar(16) | `pending`（待启用）/ `enabled` / `disabled` |
| owner_id | int, indexed | 导入人 / 创建人 |
| created_at / updated_at | datetime | |

唯一约束：`UNIQUE(tenant_id, name)`。

### `skill_pack_files`（文件清单 + 扫描结果）

| 字段 | 说明 |
|---|---|
| id / pack_id(indexed) / tenant_id | |
| path | 包内相对路径 |
| size | 字节 |
| kind | `skill_md` / `script` / `reference` / `asset` |
| risk_flags | JSON：`["network","shell_exec","absolute_path"]` 等 |

### `skill_pack_imports`（导入审计）

| 字段 | 说明 |
|---|---|
| id / pack_id / tenant_id | |
| source_type / source_ref | 来源与具体地址 |
| operator_id | 谁导入的 |
| result | `ok` / `rejected` / `failed` |
| message | 校验/扫描/失败的说明 |
| created_at | |

---

## 8. 导入管道（三种来源统一一条路）

```
      上传 .zip            填 git 地址           skills.sh 市场
          │                    │                     │
          └────────────┬───────┴──────────┬──────────┘
                       ▼
   ① 获取：解压 / clone / 从市场拉取
   ② 校验：必须有 SKILL.md；name 合法且必须等于目录名
   ③ 扫描：列出所有脚本、外联地址、危险命令 → 给风险提示
   ④ 落库：存对象存储 + 登记索引 → 状态「待启用」（脚本默认关）
```

| 步骤 | 三种来源的差异 |
|---|---|
| **zip 上传** | 限包大小；**防 zip-slip（路径穿越）**：解压后逐条校验相对路径不越界 |
| **git 地址** | 限仓库大小与克隆时长；走 **SSRF 校验**（复用工作流 HTTP 节点那套 `_guard_private_host`）；支持指定分支/tag |
| **skills.sh 市场** | **走服务端代理**（前端不直连第三方）；加缓存；尊重第三方 ToS 与包内 license |

---

## 9. 接口（照 MCP 端点的风格）

```
GET    /skill-packs                       列表（登录用户可读）
GET    /skill-packs/{id}                  详情
GET    /skill-packs/{id}/files            文件清单 + 扫描结果
POST   /skill-packs/import                上传 zip（multipart）
POST   /skill-packs/import/git            填 git 地址
GET    /skill-packs/market/search         搜 skills.sh（服务端代理）
POST   /skill-packs/market/install        从市场安装
POST   /skill-packs/{id}/enable|disable   启用 / 停用（技能包整体）
POST   /skill-packs/{id}/script-policy    脚本开关（管理员，逐个技能）
GET    /skill-packs/{id}/download         导出 zip
PUT    /skill-packs/{id}                  编辑（自建包：改说明书后重新生成 SKILL.md）
DELETE /skill-packs/{id}
```

权限与 MCP 保持一致：**读 = 登录用户；写（导入/编辑/删除/启停/脚本开关）= 组织管理员**。

---

## 10. 运行时：怎么被真正用起来

核心是 Agent Skills 的**渐进式披露**：

| 层 | 什么时候加载 | 成本 |
|---|---|---|
| ① `name` + `description` | **开机就进系统提示** | 约 100 tokens / 技能 |
| ② `SKILL.md` 正文 | 模型判断"这活该用它"才读 | 一份说明书 |
| ③ `references/` `assets/` `scripts/` | 步骤真需要时才打开 | 按需 |

落地方式：

1. 运行前把技能包目录**物化到临时目录**（从对象存储下载解包，跟工作流 `code` 节点的临时目录同一套做法）；
2. 把所有**已启用**技能包的 `name + description` 塞进系统提示；
3. 模型自己**读** `SKILL.md`、按需读附件；
4. 要**跑脚本**时，只有在"技能包级脚本开关已开"且"全局总闸已开"（见第 11 节）时才允许执行。

| 消费方 | 阶段 |
|---|---|
| 工作流「技能包节点」（≈"知识检索 + 大模型 + 按说明书干活"打包） | **Phase 2** |
| 智能体 Agent（按 description 自己挑技能包） | **Phase 3** |

---

## 11. 安全：三层开关（**注意与 `code` 节点的区别**）

先说清项目里已有的那个先例：

> `WORKFLOW_CODE_NODE_ENABLED`（`app/core/config.py:79`，默认 `True`）是**部署级环境变量**，
> 不生效于页面、没有前端 UI。关掉后 `code` 节点在校验阶段被拒，运行时抛
> `NODE_DISABLED`（可读错误）。它解决的是"**整个部署要不要允许跑代码**"。

技能包需要**三层**，前两层与它不同：

| 层 | 形态 | 作用 | 现状 |
|---|---|---|---|
| **全局总闸** | 环境变量（如 `SKILL_SCRIPT_ENABLED`） | 高安全部署**整体关掉**技能脚本执行 | **这就是 `code` 节点同款**，可复用思路 |
| **技能包级开关** | **数据库字段 + 页面开关**（`skill_packs.scripts_enabled`，默认 false，逐技能开） | 决策 ② 的落点 | ⚠️ **必须做成界面开关**，不能照搬环境变量 |
| **运行时沙箱** | 执行环境限制 | 限网络 / 限文件 / 超时 / 资源上限 | 沿用 `code` 节点的沙箱做法 |

**导入扫描**（消费方前置）：列出所有脚本、揪外联 URL、标危险命令，给风险等级 + 来源标记（内置 / 官方 / 社区）。

> **风险是真实的**：有安全机构统计，公开注册表上的技能中 **36% 存在缺陷、76 个确认含恶意载荷**。
> 技能在 Agent 内拥有 shell 与文件权限，破坏面比传统恶意包更大 —— 所以三层一个都不能省。

---

## 12. 前端（技能页的「技能包」标签）

| 界面 | 内容 |
|---|---|
| **列表** | 卡片/表格：显示名 / 一句话说明 / 来源徽章（内置·zip·git·市场·自建）/ 文件数（含脚本数）/ **脚本开关** / 状态 / ⋯ |
| **详情** | 渲染 `SKILL.md` 说明 + 文件树（脚本黄标）+ 扫描报告 + `allowed-tools` 校验结果 |
| **导入向导** | 三个入口（上传 zip / 填 git / 搜市场）→ 统一的"校验 → 扫描 → 确认启用" |
| **自建编辑器** | 名称 / description / 说明书正文 / 附件上传 → **保存时生成 SKILL.md 包**（与导入同构） |

设计语言复用现有零件：`components/settings/section-ui.tsx`（Panel / PanelToolbar / 表格类 / Chip / RowMenu / Sheet）、
`components/ui/tabs.tsx`、`confirm-dialog.tsx`。列表与 MCP 标签页保持同一观感。

---

## 13. 权限

| 动作 | 谁 |
|---|---|
| 看列表 / 详情 / 文件清单 | 所有登录用户 |
| 导入 / 编辑 / 删除 / 启用停用 | 组织管理员 |
| **脚本开关（逐技能）** | 组织管理员（开之前必须先看扫描报告） |

---

## 14. 分期与验收

| 阶段 | 交付 | 可验证产出 |
|---|---|---|
| **P1** | 3 张表 + 对象存储 + 导入管道（zip / git / 市场）+ 列表 / 详情 / 导入向导 | 从三种来源各装一个包进来、看得见文件清单、能启用停用、**脚本默认关** |
| **P2** | 运行时加载 + 工作流「技能包节点」 | 一个含 `references/` 的包在工作流里被**渐进式加载**并真的用上 |
| **P3** | 自建编辑器（产出 SKILL.md）+ 导出 zip + Agent 消费 | 界面新建一个技能包 → 导出 zip → 能被别的 Agent Skills 工具直接用 |

---

## 15. 已知风险与开放问题

| 风险 | 处理 |
|---|---|
| zip-slip（压缩包路径穿越） | 解压后逐条校验相对路径不越界 |
| git clone 体积 / 超时 / SSRF | 限大小、限时、复用 `_guard_private_host` |
| skills.sh 是第三方 | 服务端代理 + 缓存 + 尊重 ToS 与 license |
| 标准没有版本 / 依赖管理 | 平台自己加 `version` 字段（已留） |
| 字段碎片（个别工具私有的 `context: fork` 等） | 保留但不解释，原样存 |
| "会不会被触发"靠模型对 `description` 的判断，不稳 | UI 提供"测试触发"（给若干提示词看是否命中） |

**开放问题**：

1. 市场接入是否要"审核后可见"（社区包默认给谁看）？
2. 技能包是否需要跨租户共享（如平台级内置包给所有租户）？
3. 自建编辑器要不要支持"从录音/示例反推"（业界已有类似能力）？
