# 插件市场（DSH bundle）

本目录是**自建审核索引**的发布目录。后端只读 `index.json`，前端“技能 → 插件”Tab
据此展示目录；安装动作由后端调用任务引擎的 `/v1/admin/plugins/*` 完成。

## 文件

| 文件 | 说明 |
|---|---|
| `plugins.yaml` | 上架清单（人工维护，PR 审核） |
| `index.json` | 由脚本生成的 DSH format 1 索引，后端读取 |
| `plugins.example.yaml` | 清单格式示例（可复制为 `plugins.yaml`） |

## 上架一个插件

1. 编辑 `plugins.yaml`，追加条目：精确版本、来源（npm 或 git+commit）、分类、标题、上架理由。
2. 构建索引（会校验包存在、版本兼容、图标大小）：

```bash
python scripts/build_plugin_index.py \
  --manifest deploy/plugin-index/plugins.yaml \
  --out deploy/plugin-index/index.json \
  --dsh-version 0.2.2-rc.2
```

3. 提交 PR，审核来源仓库、许可证、是否执行脚本、依赖体积、最后提交时间。
4. 合并后重新构建；后端按文件 mtime 自动刷新，**无需重启**。

下架：从 `plugins.yaml` 删除条目并重新构建。已安装的不会被自动卸载，页面会显示为“已下架”。

> 只允许业务真正需要的插件。主题、图标、桌宠这类装饰 DSH 自带 Web UI 的插件，
> 在恩久自研前端里没有价值，不要上架。

## 离线部署

### 方式 A：私有 registry（推荐）

1. 在一台能访问公网的构建机启动 Verdaccio，把插件完整依赖闭包装进去，然后断开 uplink。
2. 构建离线包（npm tarball 依赖闭包 + git 镜像）：

```bash
python scripts/build_plugin_index.py \
  --manifest deploy/plugin-index/plugins.yaml \
  --out deploy/plugin-index/index.json \
  --registry https://npm.internal.example/ \
  --offline-bundle dist/plugin-bundle
```

3. 把 `dist/plugin-bundle/npm/*` 导入 Verdaccio；`git/*` 导入内网 git 服务。
4. 配置并重启任务引擎：

```env
PLUGIN_NPM_REGISTRY=https://npm.internal.example/
PLUGIN_OFFLINE=false
```

### 方式 B：本地 pnpm store（完全隔离网）

在 agent-engine 镜像构建阶段预热 pnpm store，然后：

```env
PLUGIN_NPM_REGISTRY=
PLUGIN_OFFLINE=true
```

`PLUGIN_OFFLINE=true` 时安装只走本地 store，源不可用会直接失败，不会联网。

## 配置位置

- 后端：`deploy/docker-compose.yml` → `PLUGIN_INDEX_PATH=/app/plugin-index/index.json`，
  目录只读挂载 `./plugin-index:/app/plugin-index:ro`。
- 任务引擎：`agent-engine/config.task.yaml` → `runtime.plugins`（registry / offline /
  wait_runs_timeout_s）。
- 环境变量：`deploy/.env` → `PLUGIN_MARKET_ENABLED`、`PLUGIN_NPM_REGISTRY`、`PLUGIN_OFFLINE`。

改完重启：

```bash
cd deploy && docker compose up -d api agent-engine-task
```

## 权限与安全

| 场景 | 规则 |
|---|---|
| 租户独占引擎 | 组织管理员（owner/admin）可安装 |
| 多租户共用同一 `base_url` | 仅平台超管可安装 |
| 全局任务引擎（无实例行） | 仅平台超管可安装 |
| 普通成员 | 只能浏览目录，安装按钮不可用 |

安装来源只允许索引里声明的**精确版本**；git 源固定 commit；引擎侧还有一层
主机白名单（`runtime.plugins.allowed_git_hosts`）。

## 安装期间的行为

1. 引擎先做预检（源可达、版本存在、`engines.dsh` 兼容），失败直接返回，不影响运行；
2. 进入维护态：`POST /v1/runs` 返回 503 + `Retry-After`；
3. 等待在跑任务结束（默认 300 秒），超时放弃安装，不打断任务；
4. 安装 → 丢弃会话缓存 → 校验配置；
5. 失败自动回滚到安装前快照（快照同时落盘在引擎的
   `<DSH_HOME>/plugin-snapshots/<job_id>.json`，进程崩溃时可人工恢复）；
6. 退出维护态。

前端会显示阶段与最终结果。nginx 对 SSE 路由需关闭缓冲（后端已带
`X-Accel-Buffering: no`）。

## 自检

```bash
# 引擎
curl -H "X-Engine-Token: $AGENT_TASK_ENGINE_TOKEN" \
  http://127.0.0.1:9002/v1/admin/info

# 后端目录
curl -H "Authorization: Bearer <token>" \
  http://127.0.0.1:8000/api/v1/plugins/catalog
```

`/v1/admin/info` 返回 `available: false` 时，依次检查：运行时是否 dsh、
`runtime.plugins.enabled`、pnpm/dsh 是否在 PATH、`DSH_HOME` 是否可写。
