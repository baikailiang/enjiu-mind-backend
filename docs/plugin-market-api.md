# 插件市场 API

所有接口都挂在 `/api/v1/plugins`，需要登录。目录全员可读；安装/卸载需要组织管理员，
且**多租户共用同一引擎地址时收缩到平台超管**。

## 权限规则

| 目标引擎 | 谁能安装 |
|---|---|
| 本租户独占（`purpose=task`） | 组织管理员（owner/admin） |
| 多租户共用同一 `base_url` | 平台超管 |
| 全局任务引擎（无实例行） | 平台超管 |
| 普通成员 | 只看目录与安装状态 |

## 目录

### `GET /plugins/catalog`

| 参数 | 说明 |
|---|---|
| `q` | 关键词（名称/标题/描述/作者） |
| `category` | 分类 id |

```json
{
  "title": "团队插件",
  "categories": [{"id": "office", "title": "办公"}],
  "plugins": [
    {
      "name": "dsh-office",
      "title": "Office 助手",
      "description": "Word / Excel 处理",
      "icon": "",
      "author": "team",
      "category": "office",
      "category_title": "办公",
      "latest_version": "1.2.0",
      "versions": [
        {
          "version": "1.2.0",
          "publish_timestamp": 1792000000,
          "source": {"type": "npm"},
          "engines": {"dsh": ">=0.2.0"}
        }
      ]
    }
  ]
}
```

`GET /plugins/catalog/{name}` 返回单个插件（结构同上）。

## 引擎

### `GET /plugins/engines`

```json
{
  "engines": [
    {
      "instance_id": 3,
      "tenant_id": 1,
      "name": "租户一任务引擎",
      "base_url": "http://agent-engine-task-1:9000",
      "enabled": true,
      "scope": "tenant",
      "can_install": true,
      "deny_reason": ""
    }
  ]
}
```

`can_install=false` 时前端置灰按钮，`deny_reason` 取值为
`shared_engine | global_engine | other_tenant | not_admin | engine_disabled`。

## 安装 / 卸载

### `POST /plugins/{name}/install`

```json
{"version": "1.2.0", "engine_instance_id": 3}
```

`engine_instance_id` 为 `null` 表示全局任务引擎（仅超管）。

返回 `202`：

```json
{
  "id": 18,
  "plugin_name": "dsh-office",
  "version": "1.2.0",
  "kind": "install",
  "status": "pending",
  "stage": "pending",
  "message": ""
}
```

### `POST /plugins/{name}/uninstall`

```json
{"engine_instance_id": 3}
```

### `GET /plugins/installed`

可选 `engine_instance_id`；只返回 `status=active` 的记录。

### `GET /plugins/installations/{id}`

查询单次操作状态。`status` 取值：
`pending | installing | active | removing | removed | failed`。

### `GET /plugins/installations/{id}/events`（SSE）

`Content-Type: text/event-stream`，每秒推送一次变化：

```
event: progress
data: {"id":18,"status":"installing","stage":"reloading","message":"重建引擎会话配置"}

event: done
data: {"id":18,"status":"active","stage":"done","message":"已安装 dsh-office@1.2.0"}
```

`done` 后连接关闭。nginx 需关闭该路径的响应缓冲（后端已发
`X-Accel-Buffering: no`）。

## 错误

错误体统一为：

```json
{"detail": {"code": "shared_engine", "message": "该引擎被多个租户共用，仅平台超管可安装插件"}}
```

| HTTP | code | 含义 |
|---|---|---|
| 403 | `shared_engine` / `global_engine` / `other_tenant` / `not_admin` | 权限不足 |
| 404 | `not_found` / `version_not_found` / `not_installed` | 对象不存在 |
| 409 | `already_installed` / `busy` / `engine_disabled` | 状态冲突 |
| 422 | `invalid_*` | 参数不合法 |

引擎内部的 npm/pnpm 输出不会透传给前端；只按错误码给可操作的文案。

## 引擎侧管理接口（内部）

任务引擎暴露 `/v1/admin/*`，与业务接口共用 `X-Engine-Token`：

| 接口 | 说明 |
|---|---|
| `GET /v1/admin/info` | 运行时、dsh 版本、profile、已装插件、维护态 |
| `POST /v1/admin/plugins/install` | `{name, version, source_type, source_url, source_commit}` → `202 {job_id}` |
| `POST /v1/admin/plugins/uninstall` | `{name}` → `202 {job_id}` |
| `GET /v1/admin/jobs/{id}` | 阶段、日志摘要、结果 |

安装期间 `POST /v1/runs` 返回 `503` + `Retry-After: 30`；后端任务入口会把它翻译成
“任务引擎正在安装插件，请 1-2 分钟后重试”。
