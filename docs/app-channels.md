# 通用渠道接入（企业微信机器人等）

> 版本：1.0.0（2026-10-25，P0 基座 + P1 企业微信智能机器人）
> 定位：把「平台差异」收敛到适配器，业务链路只写一遍。
> 钉钉、飞书**不经过**本模块，仍是各自独立的表与 worker，互不影响。

---

## 1. 为什么需要这一层

钉钉与飞书各自有一套：表、service、worker、端点、配置项、前端区块。再按同样方式接
企业微信 / 公众号 / 微信客服 / QQ，就是四套复制代码，每改一处要改四遍。

通用渠道层把「平台怎么收发消息」和「消息怎么跑工作流」拆开：

```
平台差异  ──►  app/channels/generic/adapters/<平台>.py    （只有这里区分平台）
业务链路  ──►  app/services/app_channel_service.py        （与平台无关）
```

业务链路负责：幂等去重 → 附件落库 → 输入映射 → 会话记忆 → 日限额 → 启动运行 →
取结果 → 回复平台。适配器只负责：验签/连接、解析入站、把文本发回去。

---

## 2. 结构

| 层 | 位置 | 职责 |
|---|---|---|
| 数据表 | `app/models/app_channel.py` | `wf_app_channels`（配置）、`wf_app_channel_messages`（幂等与审计） |
| 适配器协议 | `app/channels/generic/base.py` | `BaseChannelAdapter` / `InboundMessage` / `ChannelCapabilities` |
| 注册表 | `app/channels/generic/registry.py` | 按 `channel_type` 注册进程内单例 |
| 业务层 | `app/services/app_channel_service.py` | 配置 CRUD、加密掩码、幂等、运行、回复 |
| 管理接口 | `app/api/v1/endpoints/workflow_app_generic_channels.py` | 管理员配置渠道 |
| 回调入口 | `app/api/v1/endpoints/channel_webhooks.py` | webhook 型平台（公开，无需登录） |
| 连接进程 | `app/channels/generic/worker.py` | 托管长连接型平台（企业微信机器人） |
| 迁移 | `alembic/versions/0050_app_channels.py` | 建表 |

### 两种运行形态

| 形态 | 判定 | 谁来驱动 | 例子 |
|---|---|---|---|
| **webhook** | `capabilities.webhook = True` | FastAPI 路由，验签后 5 秒内 ack，运行放后台任务 | 公众号、微信客服 |
| **长连接** | `capabilities.webhook = False` | 独立 worker 进程里的连接体 | 企业微信机器人、QQ 官方 WS |

长连接型渠道**没有** HTTP 回调地址（接口返回 `callback_path: null`），访问
`/api/v1/channels/{type}/{id}/callback` 会 404。

---

## 3. 已支持：企业微信智能机器人

### 3.1 能力

| 项 | 状态 |
|---|---|
| 文本入站 | ✅ |
| Markdown 入站 | ✅ |
| 图片 / 文件入站 | ❌ 需要 `aibot_upload_media_*` 三段式上传与 AES 解密，等有凭据联调后再做 |
| 流式回复 | ✅ 同一 `stream.id` 逐帧下发，**每帧是全量快照** |
| 群聊 / 单聊 | ✅（群内按「会话 ID + 发送者」隔离记忆） |
| 主动推送 | ❌（只能被动回复当前消息） |
| 需要公网 | ❌ 长连接，部署在内网即可 |
| 凭据 | Bot ID + Secret |

### 3.2 协议要点（实现见 `adapters/wecom_bot.py`）

```
wss://openws.work.weixin.qq.com

订阅  {"cmd":"aibot_subscribe","headers":{"req_id":...},"body":{"bot_id","secret"}}
心跳  {"cmd":"ping","headers":{"req_id":"ping_..."}}
收信  {"cmd":"aibot_msg_callback","headers":{"req_id"},"body":{...}}
回复  {"cmd":"aibot_respond_msg","headers":{"req_id":"<原样带回>"},
       "body":{"msgtype":"stream","stream":{"id":"<stream_id>","finish":bool,"content":"..."}}}
```

两个必须遵守的点：

1. 回复必须带**收到的那个 `req_id`**，不能自己生成；
2. `stream.content` 是**全量快照**：同一个 `id` 每发一帧都会覆盖显示，
   所以业务层是「累积后整段发送」，不是把增量直接丢过去。

收到消息后会先发一帧空内容，企业微信客户端据此显示加载占位。

### 3.3 获取凭据

企业微信管理后台 → 应用管理 → 智能机器人 → 创建/查看机器人 → 复制 **Bot ID** 与
**Secret**。不需要配置回调 URL（用的是长连接模式）。

---

## 4. 部署

1. **依赖**：`websockets`（已加入 `requirements.txt`）。
2. **启动连接进程**（与 Web 服务分开跑，等价于钉钉/飞书 worker）：

```bash
python -m app.channels.generic.worker
```

3. **单实例假设**：同一个渠道被两个 worker 进程同时托管会互相挤掉连接。
   与钉钉/飞书 worker 的限制一致。
4. **状态**：worker 每 15 秒写一次 `worker_heartbeat_at`；超过 90 秒没有心跳，
   面板应展示为离线（与钉钉/飞书的判定口径一致）。
5. **配置变更**：改凭据后 worker 会在下一轮轮询（默认 15 秒）自动断开重连，
   不需要重启进程。

相关配置项：

| 配置 | 默认 | 说明 |
|---|---|---|
| `GENERIC_CHANNEL_REPLY_TIMEOUT_SECONDS` | 300 | 单条消息等待运行结果的上限，超时停止运行 |
| `GENERIC_CHANNEL_MAX_REPLY_CHARS` | 15000 | 回复截断长度 |
| `GENERIC_CHANNEL_WORKER_POLL_SECONDS` | 15 | worker 扫描配置的间隔 |
| `GENERIC_CHANNEL_WORKER_STALE_SECONDS` | 90 | 心跳过期判定 |

---

## 5. 配置步骤

**面板**：应用列表 →「分享与接入」→ 底部「其他渠道」→ 新增渠道 → 选「企业微信机器人」
→ 填名称、Bot ID、Secret、接收文本的工作流输入参数 → 创建。
创建后连接进程会在下一次轮询时建立连接，状态从「待连接」变成「已连接」。

**接口**（等价）：

```bash
# 已注册的渠道类型
GET /api/v1/apps/channel-types

# 新建
POST /api/v1/apps/{app_id}/generic-channels
{"channel_type":"wecom_bot","display_name":"客服机器人",
 "config":{"bot_id":"...","secret":"..."},"input_field":"q","is_enabled":true}

# 列表 / 修改 / 删除 / 消息记录
GET    /api/v1/apps/{app_id}/generic-channels
PATCH  /api/v1/apps/generic-channels/{channel_id}
DELETE /api/v1/apps/generic-channels/{channel_id}
GET    /api/v1/apps/generic-channels/{channel_id}/messages
```

凭据整体加密落库（Fernet），接口只回掩码（`****1234`）。

---

## 6. 新增一个平台要做什么

1. 在 `app/channels/generic/adapters/` 新建文件，继承 `BaseChannelAdapter`：

```python
class XxxAdapter(BaseChannelAdapter):
    channel_type = "xxx"                  # 唯一标识，写入 run.trigger
    display_name = "某某平台"
    capabilities = ChannelCapabilities(webhook=True, streaming=False, ...)

    def validate_config(self, config): ...      # 校验并规范化凭据
    async def parse_inbound(self, channel, request): ...   # webhook 型
    async def send_reply(self, channel, message, text): ...
    # 长连接型则实现 create_connector()，其余同上
```

2. 在 `adapters/__init__.py` 的 `_BUILTINS` 里加一行。
3. 不需要改路由、service、前端：`/apps/channel-types` 会自动带出新类型，
   面板的「其他渠道」按类型渲染。

平台独有的限制（5 秒应答、48 小时窗口、被动回复条数）由适配器自己处理，
见 `base.py` 顶部的说明。

---

## 7. 已知限制

- **媒体未接**：图片/文件入站在 `capabilities` 里明确为 False，面板不会提供映射项。
- **单实例**：连接型渠道只能起一个 worker。
- **无主动推送**：企业微信机器人只能回复当前消息，不能定时/广播。
- **失败也计入日限额**：与应用层口径一致。
- **会话记录不随渠道删除**：会话键是哈希，删渠道后这些记录不可达但会保留。
