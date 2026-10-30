# 工作流应用「分享与接入」— 部署与使用须知

> 版本：1.2.0（2026-10-25，新增「分享 / 嵌入链接生成前检查」与前后端配置分工；品牌名改由 `NEXT_PUBLIC_APP_NAME` 统一控制。1.1.0 新增公开 API 说明与大白话附录；1.0.0 对应同源转发 + 令牌脱敏 + 日限额收口）
> 适用：把某个已发布版本的工作流，作为「应用」对外提供使用（网页分享 / 嵌入 / 公开 API / 钉钉 / 飞书）。
> 本文只讲**怎么让它对别人可用**以及**必须守住的边界**；内部实现见代码注释与 `docs/workflow-module.md`。

---

## 1. 它对外暴露什么

| 渠道 | 使用者访问的地址 | 鉴权方式 |
|---|---|---|
| 分享链接 | `<面板地址>/share/<token>` | 无登录，链接即凭据 |
| 嵌入页 | `<面板地址>/embed/<token>` | 同上 |
| 公开 API | `<面板地址>/api/v1/public/apps/<token>/invoke` | 同上 |
| 钉钉 / 飞书 | 平台内机器人 | 渠道凭据（Fernet 加密存储） |

前三条共用**同一个令牌开关**（后端 `list_channels` 里三者读的是同一个条件），不存在「只关嵌入、保留分享」这种粒度。

---

## 2. 分享 / 嵌入链接：生成规则与生成前检查

### 2.1 链接是怎么拼出来的

分享链接、嵌入代码、**API 示例地址**都由前端在弹窗里现场拼装，主机名取当前页面的 `window.location.origin`：

```
shareUrl       = window.location.origin + /share/<token>
embedUrl       = window.location.origin + /embed/<token>
invokeEndpoint = window.location.origin + /api/v1/public/apps/<token>/invoke
```

推论：

1. **必须用「对方将要使用的地址」打开面板再复制**。在 `localhost:4000` 上生成的链接，发给任何人都不可用。
2. 面板更换地址（换域名 / 换端口 / 上 HTTPS）后，**此前发出去的链接全部失效**，需重新生成并分发。
3. 三条地址都指向**面板**，由服务端转发给后端。

> API 与链接的差别：链接里的主机名是**硬约束**（浏览器必须能从那里取到页面）；
> API 示例里的主机名只是**样例**，调用方可以换成任何能访问到面板的地址，不需要重新生成。

### 2.2 生成链接的 4 个前提

不满足时，弹窗里「分享链接 / 嵌入代码」两栏都是**空的**，没有东西可复制。

| 前提 | 不满足的后果 |
|---|---|
| 工作流**已发布** | 创建应用时就失败（应用固定的是某个已发布版本） |
| 应用存在且 `is_enabled = true` | 生成令牌返回 409「应用已停用」 |
| 操作者是超管或本组织 owner/admin | 应用列表里不显示「分享与接入」入口 |
| **先点「生成访问令牌」** | 分享 / 嵌入两栏为空字符串（链接里的 `<token>` 就是令牌本身） |

### 2.3 生成链接时的 6 个注意点

1. **必须在「别人要用的地址」上生成。** 链接 = 当前地址栏 + `/share/<token>`；在 `localhost` 上生成等于没发。
2. **换了地址旧链接全部作废。** 主机名焊死在链接里，无跳转变通；内网 IP 变化、换域名、上 HTTPS 都会让已发出的链接失效，且对方只会看到「打不开」。
3. **分享与嵌入是同一个开关。** 令牌一重置，分享链接和嵌入代码**同时失效**；不存在「只关嵌入、保留分享」的粒度。
4. **嵌入代码里的令牌对宿主网站是明文。** `iframe src` 里带着 `<token>`，宿主页面源码、浏览器历史、任何能看到该页源码的人都能拿到。且当前**没有任何域名白名单**，理论上任何站点都能嵌（见 §8、§10）。
5. **嵌入要求面板与宿主页同协议。** 宿主是 `https://` 而面板是 `http://` 时，浏览器以混合内容为由拦截 iframe，表现为空白框；反向（http 页嵌 https 面板）不受影响。
6. **令牌失效不是白屏。** 链接仍能打开（页面是静态的），但拉不到应用数据，显示「应用暂时不可用」——先查令牌是否被重置/撤销、应用是否被停用。

### 2.4 后端要做什么配置

**结论：没有「开启分享」这类开关**，分享能力完全由应用自身字段控制。需要核对的是数据与环境前提：

| 检查项 | 位置 | 说明 |
|---|---|---|
| `run_as_user_id` 是**同租户且未停用**的用户 | 应用配置 →「执行身份」 | 该用户失效时公开调用返回 409「应用执行身份不可用」。默认是创建人，**人员离职停号会导致分享突然失效** |
| `is_enabled = true` | 应用列表启停开关 | 停用即挡住公开调用 |
| `daily_run_limit` 合理 | 应用配置 →「每日上限」 | `0` 表示不限；过小会被 429 |
| 工作流依赖服务可达 | — | 模型 API、Milvus（有知识库节点时）、对象存储（有文件输入时）；存储不可用返回 503 |

明确**不需要**做：

- **不需要**把后端 8000 对外开放——面板转发即可，后端留在内网更安全。
- **不需要**配置 CORS——同源转发下浏览器不跨域。
  ⚠️ 例外：若前端 `NEXT_PUBLIC_API_BASE_URL` 被填了（回到直连模式），必须把面板域名加入 `CORS_ORIGINS`。

### 2.5 前端要做什么配置

| 配置项 | 位置 | 说明 |
|---|---|---|
| 同源转发规则 | `next.config.mjs` 的 `rewrites` | `/api/v1/*` → `API_PROXY_ORIGIN` |
| `NEXT_PUBLIC_API_BASE_URL` 留空 | `.env` / `.env.local` | 留空才走同源；填了回到直连 + CORS 语义 |
| `API_PROXY_ORIGIN`（跨机才需要） | 环境变量，**build 之前**设置 | 默认 `http://127.0.0.1:8000`；部署后修改无效，须重新打包 |
| 面板对外可达 | 端口 / 防火墙 / 域名 | 使用者浏览器必须能访问面板 |
| 反向代理放行 `/share/*`、`/embed/*` | nginx 等 | 这两个是**页面**不是 API，别只转发了 `/api/v1` |
| **不要**加禁止嵌套的响应头 | nginx 等 | `X-Frame-Options`、`CSP frame-ancestors` 会让嵌入变空白框 |
| 品牌名 | `NEXT_PUBLIC_APP_NAME`（`lib/brand.ts` 为唯一来源） | 登录页、侧边栏、顶栏、分享页标题都读它；改完必须重新 `next build` |

补充：页面是客户端渲染的 React 应用，浏览器需启用 JavaScript；`/share`、`/embed` 均设置了 `robots: noindex`。

### 2.6 谁负责什么

| 事项 | 后端 | 前端 | 运维 / 部署 |
|---|---|---|---|
| 令牌签发 / 失效 / 限额 / 执行身份 | ✅ | | |
| 分享页、嵌入页渲染 | | ✅ | |
| 转发规则、API 地址、品牌名 | | ✅ | |
| 端口开放、域名、HTTPS 证书 | | | ✅ |
| nginx 超时不缓冲、允许被嵌入 | | | ✅ |
| 用**对方会用的地址**生成链接 | | | ⚠️ 操作者习惯 |

### 2.7 三步验收

1. 换一台**不在本机**的设备（如手机流量）打开分享链接 → 页面能显示、能跑出结果。
2. 把嵌入代码贴进一个**空白 HTML**，用另一台机器打开 → 方框里有表单。空白多为混合内容（http/https 不一致）或被加了 `X-Frame-Options`。
3. 在分享页按 F12 → Network，invoke 请求域名应是**面板域名**，不是 `localhost`。

---

## 3. 公开 API 怎么用

> 如果调用方原本对接 MaxKB 的 `/chat/api/...`，可改用 MaxKB 兼容适配层，见
> [`maxkb-compat-api.md`](maxkb-compat-api.md)；原生 API 继续保留，两者并存。

### 3.1 地址

```
POST <面板地址>/api/v1/public/apps/<token>/invoke
```

- **不需要 Authorization**：令牌已经在路径里。
- 也可以**绕开面板直接调后端** `<后端地址>/api/v1/public/apps/<token>/invoke`——后端端点本身没变，同源转发只是浏览器侧的默认路径。内网服务直连后端时不存在 CORS 问题（CORS 只约束浏览器）。

### 3.2 Query 参数

| 参数 | 取值 | 说明 |
|---|---|---|
| `mode` | `auto`（默认）/ `json` / `stream` | 有最终结果节点且开启流式时返回 SSE；条件分支会在运行时**自动跟随实际执行的分支**。`stream` 在没有开启流式输出的最终节点时返回 400 |
| `stream_node_id` | 节点 id | 可选，仅用于调试或强制指定；LLM 节点标记「最终结果」后无需填写 |
| `conversation_id` | 调用方自定的稳定串 | 同一会话的多轮上下文；不传则本次无记忆 |
| `re_chat` | `true` / `false` | 重新生成：需同时带 `conversation_id` 与上一条回答的 `chat_record_id`，服务端会覆盖该轮 |
| `chat_record_id` | 上一条回答的 `record_id` | 仅 `re_chat=true` 时使用 |

### 3.3 请求体

两种形态，**二选一**：

- **无文件**：`Content-Type: application/json`，body 为 `{"inputs": {...}}`（不允许出现其他顶层键）。
- **有文件**：`Content-Type: multipart/form-data`；其中 `inputs` 字段是 JSON **字符串**，每个文件字段名**必须等于**开始节点里对应的参数名。文件与参数在同一个请求里提交。

```bash
# 无文件（-N 关闭 curl 自身缓冲，否则看不到流式效果）
curl -N -X POST "https://mind.example.com/api/v1/public/apps/<token>/invoke?mode=stream&conversation_id=my-session-1" \
  -H "Content-Type: application/json" \
  -d '{"inputs":{"q":"帮我总结这份材料"}}'

# 有文件
curl -N -X POST "https://mind.example.com/api/v1/public/apps/<token>/invoke" \
  -H "Accept: text/event-stream, application/json" \
  -F 'inputs={"q":"总结一下"}' \
  -F 'doc=@report.pdf'
```

### 3.4 返回

- **非流式**：`application/json`，字段 `run_id`、`status`、`outputs`、`elapsed_time`、`total_tokens`、`error_code`、`error_message`、`error_node_id`、`created_at`，以及 `record_id`（本轮的稳定记录 ID）、`knowledge_sources`（知识来源）、`reasoning_content`（思考过程）。
- **流式**：`text/event-stream`，事件依次为 `run.started` → `reasoning.delta`（模型思考过程增量，可能多条；仅最终节点、且模型返回思考时才有）→ `answer.started`（本次实际选中的最终节点）→ `answer.delta`（增量文本，可能多条）→ `run.completed` / `run.failed` / `run.stopped`。`run.completed` 额外带 `answer_node_id` / `answer_node_title` / `record_id` / `knowledge_sources` / `reasoning_content`。每 15 秒会收到一行 `: ping` 注释用于保活，解析时应忽略。
- 单次调用**硬顶 30 分钟**；超时返回流式错误。

### 3.5 分享页辅助接口

```http
GET  /public/apps/{token}/messages?conversation_id=...&limit=30
POST /public/apps/{token}/runs/{run_id}/stop
```

- `messages`：返回该会话的问答轮次（用户/助手消息、`record_id`、`knowledge_sources`、`reasoning_content`），供分享页/嵌入页恢复历史。
- `stop`：停止正在运行的一次调用；运行已结束时返回 `{"stopped":false,"status":"..."}`。

### 3.6 错误码

| 码 | 含义 |
|---|---|
| 400 | 参数错误（含 JSON 里传了文件字段、未知顶层键） |
| 404 | 应用或令牌不存在（撤销/重置后旧令牌即 404） |
| 409 | 应用已停用、执行身份不可用 |
| 413 | 文件或请求体过大 |
| 415 | Content-Type 不支持 |
| 429 | 触发限流或当日配额 |
| 503 | 文件存储不可用 |

### 3.7 调用方注意事项

1. **HTTP 客户端超时**必须大于预计运行时长（最长 30 分钟），默认 30~60 秒的客户端会自己先断开；断开后运行默认不会停止（仍消耗额度）；需要主动停止请调用 `/runs/{run_id}/stop`。
2. **流式必须禁用客户端缓冲**（curl 用 `-N`，Python `requests` 加 `stream=True` 并逐块读，Go/Java 用对应的流式读取）。
3. 客户端断开**不会**取消运行——需要中断只能等其自然结束（另有 30 分钟硬顶）。
4. 令牌被重置或撤销后，旧地址立即返回 404，调用方需要更新配置。

---

## 4. 组件与可达性

| 组件 | 必须被谁访问到 | 备注 |
|---|---|---|
| Next 面板（默认 `:4000`） | 使用者浏览器 / API 调用方 | 页面与 `/api/v1/*` 请求都打到它 |
| FastAPI 后端（默认 `:8000`） | Next 服务器（内网服务可直连） | 同源转发后，浏览器不再直连后端 |
| MySQL / Redis / Milvus | 后端 | 与分享链路无直接关系 |

同源转发（`next.config.mjs` 的 `rewrites`）带来的收益：后端可置于内网，且**前端不再需要后端 CORS 白名单**。代价是 Next 进程承载全部后端流量（含文件上传与 SSE 长连接）。

---

## 5. 构建与环境变量

### 5.1 `NEXT_PUBLIC_API_BASE_URL`（前端→后端的直连地址）

- **留空（推荐）**：走同源转发，浏览器不跨域，后端 `CORS_ORIGINS` 无需配置。
- **填写**：回到「浏览器直连后端」的旧语义，必须同时把面板域名加入后端 `CORS_ORIGINS`。
- 该变量带 `NEXT_PUBLIC_` 前缀，值在 `next build` 时**被内联进浏览器 bundle**，改完必须重新打包；只重启无效。

### 5.2 `API_PROXY_ORIGIN`（服务端转发目标）

- 默认 `http://127.0.0.1:8000`，适用于前后端**同机**部署。
- 前后端不同机 / 不同容器时必须覆盖它。
- **只在 `next build` 时求值**，结果写入 `.next/routes-manifest.json`；`next start` 直接读该产物，不重新读取 `next.config.mjs`。因此：**在部署后修改该变量并重启是无效的，必须重新打包。**
- 该变量不带 `NEXT_PUBLIC_`，不会进入浏览器 bundle。

### 5.3 构建前检查

1. 确认项目根下没有 `.env` / `.env.local` 残留 `NEXT_PUBLIC_API_BASE_URL`（否则绕过同源转发）。
2. 先 `npm ci` 保证依赖与 `package-lock.json` 一致，再 `npm run build`。
3. 任何 `NEXT_PUBLIC_*` 改动都要重新 `build`。

---

## 6. 反向代理（若面板前面还有 nginx / 网关）

后端发出的 `X-Accel-Buffering: no` 只对识货的网关有效，默认配置仍需显式调整：

```nginx
location /api/v1/ {
    proxy_pass         http://127.0.0.1:4000;
    proxy_http_version 1.1;
    proxy_buffering    off;      # 否则 SSE 会被攒成一整块后才下发
    proxy_cache        off;
    proxy_read_timeout 1900s;    # 公开调用硬顶 30 分钟，默认 60s 会拦腰掐断
    client_max_body_size 22m;    # 默认 1m 会直接 413
}
```

上传上限来自后端配置：单文件 `WORKFLOW_INPUT_MAX_BYTES`（默认 20MB）、整包 `WORKFLOW_INPUT_MAX_REQUEST_BYTES`（默认 22MB）。

---

## 7. 流式输出的隐性约束

公开调用的 SSE 有 15 秒心跳（`: ping`），另两条流（RAG 问答首字前、工作流运行流）同样是 15 秒。

Next 代理实测：

| 静默间隙 | 结果 |
|---|---|
| 15 秒（= 后端心跳节奏） | 正常，事件准时到达 |
| 40 秒 | **后续事件丢失**，连接不报错但不再转发 |

结论：**心跳间隔不得大于 15 秒量级**。新增长耗时流式接口时，若上游可能长时间无输出，必须保留心跳，否则经过面板代理会出现「页面一直转圈，最后一次性出结果」或干脆卡死。

另外 Next 进程会同时持有全部 SSE 长连接，容量需按并发数预留。

---

## 8. 安全边界

1. **链接等同密码。** 令牌为 32 字节随机串，无登录态；泄露即可被使用。不建议在公开群、工单、截图中传播。页面已设 `robots: noindex`，但那只挡搜索引擎。
2. **执行身份 `run_as_user_id` 决定匿名调用者的数据视野。** 匿名请求完整继承该用户的知识库可见范围与模型额度。**分享前必须确认这个身份不该看到的东西确实看不到。**
3. **日限额 `daily_run_limit` 只在单进程内严格成立。** 判定与建运行记录已收口到同一把进程内锁（`_START_LOCK`）内，因此同一 uvicorn 进程内的并发不会穿透；但接了钉钉/飞书 worker（独立进程）或启用多个 uvicorn worker 后，各进程各有各的锁，仍可能超限。跨进程收口需 DB 行锁或 Redis 计数器。
4. **令牌泄露时的处置**：在「分享与接入」里重新生成令牌（旧令牌立即失效）或撤销公开访问；需要立刻中断服务时直接停用应用（公开调用返回 409）。
5. **令牌明文入库**：为支持管理员随时回看，`wf_workflow_apps.access_token_plain` 保存明文（接口仅对管理员返回）。数据库或备份泄露等同于全部分享链接泄露。
6. 报错文案中的 URL 已做脱敏（显示为 `/public/apps/{token}`），不会把令牌渲染到页面。

---

## 9. 交付前验收清单

1. 用**对方将使用的地址**打开面板 → 复制分享链接。
2. 换一台**不在本机**的设备（如手机流量）打开该链接 → 页面正常显示。
3. 填写参数点「运行」→ 有结果；浏览器 DevTools 的 Network 里，invoke 请求域名应为**面板域名**而非 `localhost`。
4. 带文件的输入跑一次，验证上传与大小限制。
5. 含流式节点时，文字应**逐步出现**，而非最后一次性刷出。
6. 把嵌入代码贴进一个空白 HTML，确认 iframe 可用。
7. 用 API 页签给的 curl 命令，在**另一台机器**上跑通（含 `-N`）。
8. 断网或停后端，确认报错文案中**不出现令牌**。
9. 用 `run_as_user_id` 对应身份自测：该身份无权访问的知识库，分享页也应检索不到。

---

## 10. 已知限制（未处理项）

- 失败运行同样计入日限额（计数口径是运行记录条数，不区分成败）。
- 客户端断开 SSE 不会停止运行：运行会继续执行并落库，仍消耗模型额度（另有 30 分钟硬顶）。
- 多进程 / 多副本部署下，日限额不严格（见 §8.3）。
- 分享 / 嵌入 / 公开 API 三者共用一个令牌开关，无独立安全边界（嵌入依赖 iframe，无 referer 校验）。
- 钉钉 / 飞书 worker 假设单实例运行；更换凭据需重启 worker 进程。

---

## 附录 A：大白话版（给交付 / 运维同事）

技术版看上面，这版说人话。一共 12 条，按「最容易踩」排序。

### A1. 链接上的地址，是你"站在哪"生成的时候抄下来的

分享链接像一张请柬，地址不是系统里存好的，而是**你点"复制"那一刻，系统看了看你现在用的地址，抄下来的**。你坐在本机用 `localhost:4000` 去复制，请柬上就印了 `localhost`——同事拿到会去找**他自己电脑**，那儿什么都没有。

→ **一定要先用"别人会用的地址"打开面板，再复制链接。**

### A2. 换了地址，旧链接会悄悄失效

链接里的地址是焊死的，没有"跳转"余地，也不像短链能改指向。哪天内网 IP 变了或换了域名，**之前发出去的链接全部作废**，得重发。对方看到的只是"打不开"，不会提示你。

→ 建议给机器配固定 IP 或域名。

### A3. 后端现在可以藏起来了，但面板成了唯一的门

以前是"同事的浏览器"直接去敲后端的门，所以后端必须对外敞开，还要登记"允许哪些网页来找我"（CORS 白名单）。现在中间多了个前台：浏览器只跟前台说话，前台转身把话带给后端。

→ 好处：后端可以放内网。代价：**面板挂了所有人都用不了**，它的带宽也要扛住所有流量（含别人上传的文件）。

### A4. 改了后端地址，光重启没用，得重新打包

`next build` 是"印刷厂开印"，印出来的那摞纸（`.next` 目录）上已经印死了"后端在 127.0.0.1:8000"。`next start` 只是"把纸发给别人看"，不改字。重启一百次，纸上还是原来的字。

→ 前后端同一台机器：什么都不用管。后端在别的机器/容器：必须**打包之前**设好 `API_PROXY_ORIGIN` 再重新打包。

### A5. 别复制那个 `.env` 文件

`.env.example` 是配置模板。原来的模板里写着 `NEXT_PUBLIC_API_BASE_URL=http://localhost:8000`，谁照着复制成 `.env`，就等于**把同源转发整个关掉**，回到浏览器直连后端的老路。

→ 模板已清空该行。部署前花十秒确认机器上没有残留的 `.env` / `.env.local` 覆盖了它。凡是 `NEXT_PUBLIC_` 开头的配置，改完都要重新打包。

### A6. 前面要是有 nginx，它的三个默认习惯会坏事

1. **爱攒话**：流式输出被它攒成一整段再传 → AI 憋半天，最后一次性蹦出来。
2. **没耐心**：默认 60 秒不出声就挂电话，可公开调用允许跑 30 分钟。
3. **嫌包裹大**：默认只让过 1MB，而这里允许 20MB。

→ 三项都得改（见 §6）。症状看起来像后端坏了，其实是门卫拦的。

### A7. 流式输出不能沉默超过 15 秒

实测：中间安静 15 秒没事；安静 40 秒，后面的内容就丢了——连接不断、也不报错，就是再也不来。

现在没事，因为后端每 15 秒必说一句废话（`: ping`）报平安。但这是**隐形规矩**，代码里没有强制检查。以后谁把心跳改大，或新加一个"要等两分钟才出结果"的接口却没加心跳，功能就会莫名卡死，而且**连报错都没有**。

### A8. 分享出去的链接，等于把钥匙发出去了

拿链接的人就是有权限的人，不需要登录。它不像"发个文件"，是"发一把钥匙"。

我已经做了脱敏：报错时页面只显示 `{token}` 占位符，不会把真钥匙打出来。但这只防"意外显示"，防不了你主动贴到群里。

→ 发错人了：重新生成令牌（旧链接当场失效），或直接停用应用（公开调用立刻被拒）。"不让搜索引擎收录"只防百度谷歌，不防人。

### A9. 分享前一定看一眼"用谁的身份在跑"

别人用链接时，系统是**借某个指定员工的账号**去查知识库的（弹窗里那个"执行身份"）。相当于你给别人一张"以张三名义办事"的委托书——张三能看到的，拿委托书的人都能看到。

→ 功能全正常、页面也能用，但**别人能查到本该保密的知识库**，这是最容易出事的地方。分享前拿那个身份自测一遍。

### A10. "每天最多几次"只在单进程里算数

设了"每天最多跑 10 次"，现在是"查数和记账一次做完"，所以**同一个后台进程里并发刷也刷不破**。

但如果同时开了两个后台进程（接了钉钉机器人——它是单独跑的程序；或后端开了多 worker），就是**两个人各拿一个本子记账**，互相看不见，加起来就超了。

→ 有钉钉/飞书或开多进程时，这个上限只是"大概的上限"。

### A11. API 的地址也是"当场抄"的，但可以改

API 页签给的 curl 示例，主机名同样是**你打开弹窗时面板的地址**，所以在 `localhost` 上生成的示例直接复制出去是跑不通的。

但和分享链接不同：**API 示例里的地址只是样例，不是死的**。把其中的主机名换成对方能访问到的面板地址即可，不需要重新生成。内网服务也可以跳过面板，直接调后端 `http://后端:8000/api/v1/public/apps/<token>/invoke`。

调用要点就四条：**不需要 Authorization**（令牌在路径里）；**有文件就整包一起发**（multipart，文件字段名等于参数名）；**要流式就得关掉客户端缓冲**（curl 加 `-N`）；**客户端超时要设够**（最长 30 分钟），而且中途断开**不会**停止运行，照样烧额度。

### A12. 给同事之前，花五分钟走一遍

1. 用**对方会用的地址**打开面板，复制链接。
2. **拿手机流量**（不连你公司 WiFi）打开链接，页面能出。
3. 填参数点运行，能出结果。
4. 按 F12 → Network，看那条 invoke 请求——**域名应该是你的面板地址，不是 localhost**。
5. 传个文件跑一次。
6. 有流式节点时，字应该是**慢慢往外蹦**，不是最后一下全出来。
7. 拿 API 页签的 curl 在**另一台机器**上跑通。
8. 故意把后端停掉，报错里**不该出现真令牌**。

---

## 附：相关代码位置

| 主题 | 位置 |
|---|---|
| 应用模型与令牌字段 | `app/models/workflow_app.py` |
| 令牌签发 / 校验 / 撤销 | `app/services/workflow_app_service.py` |
| 公开调用协议（JSON / SSE） | `app/api/v1/endpoints/workflow_app_public.py` |
| 渠道总览与状态 | `app/services/workflow_channel_service.py` |
| 钉钉 / 飞书 消息接入 | `app/channels/dingtalk_worker.py`、`app/channels/feishu_worker.py` |
| 运行正文的数据权限 | `app/services/workflow_run_access.py` |
| 日限额权威判定与临界区 | `app/core/workflow_engine/runner.py`（`count_today_app_runs` / `_db_create_run` / `_START_LOCK`） |
| API 示例与分享链接生成 | 前端 `components/workflow-app/app-share-dialog.tsx`、`lib/api.ts` |
| 同源转发配置 | 前端 `next.config.mjs` |

## 4. 分享页 / 嵌入页增强（P1–P3）

### 4.1 应用展示与访问设置

管理端通过 `PATCH /api/v1/apps/{app_id}` 更新（仅管理员）：

| 字段 | 说明 |
| --- | --- |
| `prologue` | 开场白（历史为空时显示） |
| `theme_color` | 主题色（#RRGGBB） |
| `logo_url` / `background_url` | LOGO / 聊天背景 |
| `user_avatar_url` / `assistant_avatar_url` | 头像 |
| `disclaimer_text` | 免责声明 |
| `show_source` / `show_history` / `show_reasoning` | 是否展示知识来源 / 历史 / 思考过程 |
| `access_code` | 公开访问口令（留空取消） |
| `whitelist_enabled` / `whitelist` | IP/CIDR 白名单 |
| `client_daily_limit` | 每客户端（IP）每日运行上限，0=不限 |

公开应用详情（`GET /public/apps/{token}`）会返回上述展示字段和 `requires_access_code`、`client_daily_limit`，但不返回白名单内容。

### 4.2 公开访问控制

```http
POST /public/apps/{token}/auth     body: {"code":"..."}
```

- 校验通过返回 `grant`（12 小时有效），后续请求带 `X-App-Access-Token: <grant>`；也可直接带 `X-App-Access-Code`。
- 未通过/未带口令返回 401；IP 不在白名单返回 403；超过客户端日限额返回 429。
- 白名单与口令只作用于分享页/嵌入页/公开接口，不影响 MaxKB 兼容 API（Bearer 令牌）。

### 4.3 回答反馈

```http
POST /public/apps/{token}/records/{record_id}/vote   body: {"vote":"like|dislike","reason":"..."}
GET  /api/v1/apps/{app_id}/votes                     # 管理员查看计数与最近反馈
```

`record_id` 来自 `run.completed` 或 `/messages` 返回的 `record_id`。

### 4.4 嵌入方式

- 全屏/移动端 iframe：`/embed/{token}`；移动端高度用 `100dvh`。
- 浮窗脚本：

```html
<script src="https://<前端域名>/embed.js"
        data-token="<应用访问令牌>"
        data-position="right"      <!-- right/left -->
        data-color="#0f766e"
        data-title="在线助手"></script>
```

脚本会在右下角生成浮窗按钮，点击加载 `/embed/{token}?float=1`；iframe 通过 `postMessage` 上报内容高度，父页面自动调整高度。

## 5. 显示设置扩展（P4）

管理端「分享与接入 → 显示设置」是一个独立的双栏弹窗：左侧实时预览，右侧分「外观 / 内容 / 访问控制」三组，统一保存。新增字段仍走 `PATCH /api/v1/apps/{app_id}`：

| 字段 | 说明 |
| --- | --- |
| `header_text_color` | 头部标题字体颜色（#RRGGBB，空=跟随主题） |
| `locale` | 分享页固定文案语言：`zh-CN` / `en-US`（不翻译工作流输出） |
| `show_user_avatar` / `show_assistant_avatar` | 是否展示提问用户 / AI 回复头像 |
| `float_icon_url` | 浮窗入口图标 |
| `float_position` | 浮窗默认位置：`{"side":"left|right","offsetX":0-500,"vside":"top|bottom","offsetY":0-500}` |
| `float_draggable` | 浮窗图标是否可拖拽（位置记在访问者浏览器 localStorage） |
| `show_execution_detail` | 是否展示节点执行详情 |
| `guide_image_url` / `show_guide_image` | 浮窗引导图及开关 |
| `allow_share_conversation` | 是否允许把对话生成只读分享链接 |

### 5.1 图片素材上传（MinIO）

```http
POST /api/v1/apps/{app_id}/assets        # multipart: purpose + file
GET  /api/v1/public/app-assets/{key}     # 公开只读
```

- `purpose`：`logo` / `background` / `user_avatar` / `assistant_avatar` / `float_icon` / `guide_image`。
- 只按文件头识别 PNG/JPEG/GIF/WEBP，拒绝 SVG；单文件 ≤10MB。
- 对象写入 `STORAGE_TYPE` 指定的存储（生产为 MinIO），key 为 `workflow-apps/{tenant}/{app}/{purpose}-{uuid}.{ext}`；重复上传同一用途会删除旧对象。
- 上传接口只写对象、不落字段：弹窗点「取消」不会改变已保存配置，点「保存」才写入 `*_url` 并生效。
- 公开地址由后端代理输出（不依赖 MinIO 桶的公开读策略），响应带一年 `immutable` 缓存。
- 上传后未点「保存」就关闭弹窗时，对象已写入 MinIO 但不会被引用；key 带随机串、不对外暴露，可在对象存储里按前缀定期清理。

### 5.2 执行详情

开启 `show_execution_detail` 后，运行结果与 `/messages` 的助手消息会带有 `execution_steps`：

```json
[{"title":"知识检索","node_type":"knowledge_retrieval","status":"succeeded","elapsed_ms":320}]
```

只包含节点标题、类型、状态和耗时，**不包含**节点 ID、提示词、配置和节点输出。

### 5.3 对话分享（只读）

```http
POST /public/apps/{token}/shares                        body: {"conversation_id":"..."}
GET  /public/apps/shares/{share_token}                  # 无需应用令牌
```

- 需先开启 `allow_share_conversation`，否则 403。
- 链接形如 `/share/c/{share_token}`，7 天有效；数据库只存 token 的 SHA-256。
- 关闭开关后该应用所有分享链接立即失效；分享页只展示应用品牌、问答内容，以及按开关展示的思考过程/知识来源/执行详情。

### 5.4 浮窗脚本配置

`embed.js` 会读取 `GET /api/v1/public/apps/{token}` 的显示设置，图标、颜色、默认位置、标题以应用配置为准；`data-*` 仅作为加载前的兜底。开启 `float_draggable` 后，访问者可拖拽图标，位置保存在其浏览器中。
