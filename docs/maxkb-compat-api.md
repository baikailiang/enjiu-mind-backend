# MaxKB 兼容 API

面向原本对接 MaxKB 对话 API 的系统。适配层只做协议翻译，底层仍调用 enjiu-mind 的公开应用运行接口，协议对齐 MaxKB v2 开源实现。

## 1. 地址与认证

- Base URL：`<后端地址>/chat/api`
- 认证：`Authorization: Bearer <应用公开访问令牌>`（也接受 `X-Api-Key`）
- 令牌在「分享与接入」里生成；撤销/重置后旧 Key 立即失效。
- 也支持 MaxKB 的 app_id 路径形式：`/chat/api/{app_id}/...`，`app_id` 仅占位，实际按 Bearer Key 定位应用。

## 2. 响应包络

非流式接口统一返回 `{code, message, data}`；业务失败也返回 HTTP 200 + `code: 500`。

```json
{"code": 200, "message": "Success", "data": {...}}
```

## 3. 接口

### 获取会话 ID

```http
GET /chat/api/open
Authorization: Bearer <token>
```

`data` 为 chat_id 字符串：`{"code":200,"message":"Success","data":"<chat_id>"}`。
后续把 `chat_id` 放到对话路径中，适配层会把它作为会话标识。

### 应用信息

```http
GET /chat/api/application/profile
Authorization: Bearer <token>
```

`data` 含 MaxKB 同名字段：`id/name/desc/prologue/icon/type/dialogue_number/
problem_optimization/stt_*/tts_*/file_upload_enable/file_upload_setting/
work_flow.nodes(base-node)/show_source/show_exec/show_share/language/主题字段`。
`work_flow.nodes` 里的 `base-node` 由开始节点输入合成（`user_input_field_list` /
`chat_input_field_list` / `api_input_field_list`），客户端可以据此渲染表单。
另有增量字段 `input_fields` / `input_field_list` / `description`。

### 对话

```http
POST /chat/api/chat_message/{chat_id}
Authorization: Bearer <token>
Content-Type: application/json
```

```json
{
  "message": "用户问题",
  "stream": false,
  "form_data": {"domain": "教育"},
  "re_chat": false,
  "chat_record_id": null,
  "image_list": [],
  "document_list": []
}
```

多文件请使用 `multipart/form-data`，文件字段名为 `image_list` / `document_list` / `other_list`（也支持目标字段名）。文档一次最多 10 个，图片最多 4 个；文档节点会按上传顺序把多份文档解析结果拼接成一段文本。

非流式响应（`data`）：

```json
{
  "chat_id": "...",
  "id": "<record_uid，跨 re_chat 稳定>",
  "operate": true,
  "content": "最终回答",
  "is_end": true,
  "answer_list": [{"view_type": "ai-chat-node", "content": "最终回答",
                   "runtime_node_id": "...", "chat_record_id": "...",
                   "child_node": {}, "real_node_id": "...", "reasoning_content": ""}],
  "completion_tokens": 12,
  "prompt_tokens": 34
}
```

另有增量字段 `answer/status/run_id/outputs/knowledge_sources/error/chat_record_id`。

流式响应为 SSE `data: {...}` 帧，字段对齐 MaxKB：`chat_id/chat_record_id/operate/
content/node_id/up_node_id_list/is_end/usage{completion_tokens,prompt_tokens,total_tokens}/
node_type/runtime_node_id/node_name/view_type/child_node/node_is_end/real_node_id/
reasoning_content/node_status`，结束帧 `is_end=true`。

模型返回思考过程时，思考增量放在 `reasoning_content`、正文放 `content`（与 MaxKB 一致）；
思考帧在正文帧之前。节点可用 `show_reasoning: false` 关闭思考的输出与落库。

### 重新生成（re_chat）

`re_chat: true` + `chat_record_id`：排除旧轮次历史、复用同一 `chat_record_id`
（record_uid）重跑并覆盖旧答案；响应里的 `id` 不变。记录不存在时返回
`code 500 / "Conversation record does not exist"`。重跑仍会重新沉淀长期记忆。

### OpenAI 兼容对话

```http
POST /chat/api/{app_id}/chat/completions
Authorization: Bearer <token>
```

也支持不带 app_id 的 `/chat/api/chat/completions`（同样按 Bearer Key 定位应用）。

```json
{
  "messages": [{"role": "user", "content": "你好"}],
  "stream": false,
  "chat_id": "可选，复用会话",
  "form_data": {"domain": "教育"}
}
```

- 只取最后一条消息的 `content`；只支持文本，文件请走 `chat_message` 的 multipart。
- 非流式返回标准 `chat.completion`：`id`=record_uid，`choices[0].message.content`，
  `finish_reason=stop`；choice 上附带 MaxKB 的 `chat_id`/`answer_list`，`message.reasoning_content`
  带思考过程，`usage` 汇总 token。
- 流式返回 `chat.completion.chunk`，`delta.reasoning_content` 为思考增量、`delta.content` 为正文，
  结束帧 `finish_reason=stop`；与 MaxKB 一致**不发** `[DONE]`。
- 错误返回 `{"error": {"message", "type", "param", "code"}}` + HTTP 4xx（429 保留限流语义）。

### 历史记录与知识来源

```http
GET /chat/api/historical_conversation/{chat_id}/record/{record_id}
GET /chat/api/historical_conversation_record/{chat_id}?current_page=1&page_size=20
```

记录详情 `data` 含 MaxKB 同名字段（`id/chat_id/problem_text/answer_text/
message_tokens/answer_tokens/run_time/index/answer_text_list/create_time/
update_time/...`），以及：

- `answer_text_list[].reasoning_content`：该轮回答的思考过程
- `knowledge_list`：`[{id, knowledge_name, knowledge_type}]`
- `paragraph_list`：知识检索命中片段（`id/title/content/score/knowledge_id/
  document_id/document_name/hit_handling_method/...`）
- `execution_details`：节点执行明细（`name/type/status/run_time/index/...`）

数据取自节点执行记录，知识库无文档命中时为空数组。列表接口返回
`{total, records, current, size}`。所有路径都有 `/{app_id}/...` 占位形式。

## 4. 参数映射

- `message` → 应用的 `question` 字段（不存在时用 `q` 或第一个字符串输入）。
- `form_data` → 应用开始节点的同名字段（必填校验、默认值生效）。
- `chat_id` → 会话标识；`chat_record_id` → record_uid。
- `stream` → 原生公开 API 的 `mode=stream` / `mode=json`。
- `image_list` / `document_list` / `other_list` → 应用的图片/文档输入字段。
- `node_id`、`runtime_node_id`、`node_data`、`child_node` 等 MaxKB 调试字段不参与映射（可原样传，不报错）。

## 5. 限制

- 只支持已发布工作流应用；SIMPLE 应用不支持。
- 音频、STT/TTS 不支持（音频上传返回 code 500）。
- JSON 里的远程文件 URL/base64 不下载；文件请走 multipart。
- API Key 复用应用公开访问令牌，不单独维护多 Key/过期/跨域配置。
- 浏览器直连需把第三方域名加入 CORS 白名单（默认只放行 localhost:3000/4000）。
- 历史记录按应用级令牌共享（令牌没有用户身份），同一令牌可读该应用全部会话记录。

## 6. 全量工作流迁移覆盖

见工作流模块文档；要点：188 个 MaxKB 工作流 176 个已迁移、发布并建应用（默认租户），
节点类型全量映射（含循环/聚合/参数提取），条件运算符归一，知识来源接口见上。
