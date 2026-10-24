# 智能问答（多模态 RAG）

全新独立模块（后端 `/api/v1/chat` + 前端 `/rag-chat` 页面），只读检索 Milvus，
不改动任何文档解析 / 向量化入库链路。

## 链路

```
POST /api/v1/chat/conversations/stream
  {conversation_id?, client_conversation_id?, kb_id?, doc_ids?(=task_id),
   query, client_message_id, top_k?}
        │
        ├─ 会话：服务端 rag_conversations/rag_messages 是唯一事实来源；
        │  conversation_id 为空时首条消息原子创建会话，kb_id 固定在会话上
        ├─ 历史：服务端按会话读取有效问答对（failed 整对跳过、stopped 带未完成标记）
        ├─ 多轮检索改写：疑似追问时先改写成独立问题（失败回退「上轮问题 + 当前问题」）
        ├─ 检索：haystack.pipelines.search（向量按知识库选的模型同源生成）
        ├─ Citation 组装：rag_chat_service.hit_to_source（音视频带时间戳/播放地址，
        │  文档带章节/段落；现有分块无页码，page_number 恒 null 前端降级）
        ├─ SSE event: meta      ← conversation_id / user_message_id / assistant_message_id
        ├─ SSE event: sources   ← Top-K 引用源完整元数据（先于文字）
        ├─ LLM：workflow 引擎 chat_completion(stream=True)（三家 SDK 分支自动
        │  降级为非流式，其余走 OpenAI 兼容 SSE 解析）；prompt 强制 [n] 引用注入
        ├─ SSE event: message   ← 逐段增量 {"delta": "..."}（含 [1] 角标）
        ├─ SSE : ping           ← 心跳（首字延迟期间，默认 15s）
        ├─ SSE event: done      ← 耗时 / 字数 / token 用量 / 最终状态
        └─ SSE event: error     ← 任何环节异常的人话提示（后仍补 done 统一收尾）

消息表状态：assistant 为 streaming → completed / empty / failed / stopped；
用户停止时服务端在取消回调里落盘部分内容并标记 stopped；重新生成原地覆盖
最后一条 assistant（不新增 user 消息），首字前失败会恢复原回答。
```

无命中兜底：`sources` 推空数组 + 固定话术打字机推送（`done.empty=true`），
**绝不带空上下文去问大模型**。

## Citation 元数据（SourceReference）

通用：`chunk_id / doc_id(task_id) / doc_name / doc_type(text|pdf|audio|video) /
score / snippet`。文本另有 `page_number(null，降级用 section) / paragraph_index
(=chunk_index)`；音视频另有 `media_url(相对路径) / start_time / end_time(秒) /
formatted_time(如 02:05 - 02:40)`。缺时间戳的存量数据时间字段为 null，
前端从 00:00 播放并降级展示。

## 音视频播放与鉴权

- `media_url` 是相对路径，前端拼站点地址 + 短时效 token：
  `POST /chat/media-token`（登录态换发，scope=media，默认 30 分钟，
  `CHAT_MEDIA_TOKEN_EXPIRE_MINUTES`）→ `GET /chat/media/{task_id}?token=...`。
  `<video>` 标签发不了 Authorization 头，且独立短 token 把 src 明文暴露面压到
  最小；过期由前端自动换发重载。
- 媒体端点复用 `import_task_service.task_source_file`（受控目录校验防越界），
  inline 返回；Starlette 0.37 的 FileResponse 不支持 Range，端点内自实现
  `Range -> 206`（单区间，1MB 分块回读），播放器拖进度条 / 按时间点 seek 可用。
- 前端播放器：`media-player-dialog.tsx`，`onLoadedMetadata` 后
  `currentTime = start_time` 并自动播放；播放进度落在片段区间内时高亮转写文稿。

## 前端

- 页面 `/rag-chat`（侧边栏「AI 工作台 → 智能问答」）。**消息存服务端**
  （`rag_conversations` / `rag_messages`）；localStorage 只存
  `enjiu_rag_last_conversation_v1:{tenant}:{user}` 用于刷新恢复，登出清理
  `enjiu_rag_` 前缀键。
- 顶栏「会话」抽屉：会话列表 / 新建 / 重命名 / 删除；知识库固定在会话上，
  已有消息时切换知识库会确认并开启新会话。
- `[n]` 角标：react-markdown + 自定义块级组件递归拆字符串（citation.tsx），
  序号越界（模型编造）原样保留为纯文本；音视频角标点击开播放器，文本角标开
  溯源侧栏（切片原文 / 段落 / 相似度）。
- 参考溯源面板：每条回答下方平铺全部素材，音视频卡片带「播放」按钮。
- 对话控制：停止生成（AbortController 断流，服务端取消时落盘部分内容并标记
  stopped）、重新生成（仅最后一条回答，原地覆盖）、复制回答、加载更早消息。
- SSE 客户端复用 `components/workflow/sse.ts`（POST + Bearer + 心跳容忍），
  新增 `meta` 事件用于拿到服务端 message id。

## 容错矩阵

| 场景 | 行为 |
| --- | --- |
| 检索 0 命中 | 兜底话术 + `done.empty`，不调 LLM |
| Milvus / 向量服务不可用 | `error` 事件（知识检索暂时不可用）+ done |
| 模型中心无可用 LLM | `error` 事件引导到模型中心配置 |
| LLM 中途报错 / 返回坏数据 | `error` 事件 + done，已生成部分保留 |
| 媒体 token 过期 | 前端自动换发并重载一次 |
| 用户点停止 | 前端 abort 断流；服务端取消上游请求，已收内容落库并标记 `stopped` |
| 用户问题重复提交 | 会话内 `client_message_id` 唯一，重复请求 409 让前端拉取 |
| 同一会话并发发送 | 检测到 streaming 消息返回 409「正在生成」 |
| 服务进程被杀 | 超过 `RAG_CHAT_STALE_STREAM_MINUTES` 的 streaming 消息按 failed 对账 |
| 重新生成首字前失败 | 恢复原回答，不让一次重试丢掉可用答案 |
| 音视频无时间戳 | 从 00:00 播放，时间标签降级 |

## 配置（.env）

```ini
RAG_CHAT_HISTORY_TURNS=6        # 注入 prompt 的历史轮数
RAG_CHAT_PROMPT_MAX_CHARS=16000 # prompt 总字符预算（历史填不完就不填）
RAG_CHAT_HISTORY_MESSAGE_MAX_CHARS=2000
RAG_CHAT_TITLE_MAX_CHARS=40     # 首条问题生成标题的截断
RAG_CHAT_STALE_STREAM_MINUTES=10 # 陈旧 streaming 对账阈值
RAG_QUERY_REWRITE_MODE=heuristic # off/heuristic/always：多轮检索改写
RAG_QUERY_REWRITE_TIMEOUT=10
RAG_QUERY_REWRITE_MAX_TOKENS=128
RAG_QUERY_REWRITE_MAX_TURNS=3
RAG_QUERY_REWRITE_MODEL_ID=0    # 可选专用改写模型（模型中心 id）
RAG_CHAT_SNIPPET_CHARS=500      # 引用源 snippet 截断
CHAT_SSE_HEARTBEAT_SECONDS=15   # SSE 心跳间隔
CHAT_MEDIA_TOKEN_EXPIRE_MINUTES=30
# 检索最低相似度（低于该值的命中直接丢弃）
RAG_MIN_SCORE=0.45
# 作答模型：模型中心「深度思考」记录（RAG_LLM_MODEL 可按名指定）
```

`RAG_MIN_SCORE` 的必要性：Milvus 的 `top_k` 是「返回最像的 K 条」，全库都不相关时
也会硬凑出 K 条（实测无关问题照样拿到 0.32~0.38 的余弦）。不过滤的话，上面的
「检索 0 命中 → 兜底话术」永远触发不了，模型只能带着一堆噪声作答、还给它们编角标。

## 2026-10-13 真机测试后的修复（7 组）

| # | 问题 | 修法 |
| --- | --- | --- |
| 1 | **音视频向量被文档索引覆盖删除**：`_index_document` 跑的 `delete_by_task(task_id)` 把同任务刚写的 audio/video 行整批删掉（真库实测 audio=0/video=0），导致检索永远产不出音视频来源 → 时间点跳转不可用 | ①`delete_by_task` 支持 `media_types` 限定，三个索引器各清各的；②文档索引只在音视频都没产出时兜底 |
| 2 | **「全部知识库」提问必失败**：前端默认 `kb_id=null` → `resolve_kb_embedding` 直接返回 None → 抛「没有解析到向量模型」 | `kb_id` 为空时回落到**当前租户默认向量模型**；前端默认选中第一个知识库、无库时禁用提问 |
| 3 | `/chat/rag/stream` 不校验 `kb_id` 可见性，安全全押在 Milvus 前置过滤上 | 进流前做钥匙包判定，不可见直接 404（不泄露存在性） |
| 4 | Milvus 旧 schema 集合会**静默丢弃**租户过滤（fail-open） | 改为抛错拒绝检索（fail-closed），兼容责任交给迁移脚本 |
| 5 | 检索无相似度阈值（见上） | 新增 `RAG_MIN_SCORE` |
| 6 | 纯空格 query 通过校验、Range 起点越界返 200 而非 416、引用编号 ≥100 不识别、`format_timecode(inf)` 溢出、`media_type` 大小写敏感、若干注释与实现不符 | 逐条修（见各文件注释） |
| 7 | `.env` 未设 `SECRET_KEY` → 用仓库默认值，可伪造任意用户/超管 JWT | `.env` 注入强随机密钥 + 启动自检（非开发态仍为默认值则拒绝启动） |
| 8 | **向量化失败的提示无法定位问题**：只报一句「向量化服务不可达（<endpoint>）：...」，看不出**是哪个知识库、哪个模型、地址是多少**，也分不清「服务没启动」与「配置指错了」 | 失败提示补上库名 / 模型名 / 登记地址 + 两条出路（启动服务 或 到模型中心改绑）。导入与重建索引路径走 `import_task_service._vectorization_failure_message`，检索路径走 `rag_chat_service.retrieval_failure_detail`，两者共用 `embedding_client.unreachable_hint`；**只在向量化阶段失败时**才补（解析阶段失败补这些反而误导） |

**真机复验（修复后）**：mp3 → Milvus `media_type=audio`；mp4 → `media_type=video`；
SSE 返回 `doc_type=audio`（`start_time=0.1`、`formatted_time=00:00 - 00:16`、`media_url`）
与 `doc_type=video`（`start=0.3`、`00:00 - 00:07`）；不传 `kb_id` 可正常作答；
无关问题 `retrieved=0` 走兜底话术。

> ⚠️ **改完这些代码必须重启 Celery worker**：worker 是长驻进程，不会像
> `uvicorn --reload` 那样自动加载新代码。实测漏重启会让导入任务在
> `delete_by_task()` 处 `TypeError` 而整批失败。

## 测试

`tests/test_rag_chat.py`：时间码格式化、doc_type 映射、Citation 组装
（音视频/文档/缺时间戳/长文本截断）、历史预算与引用剥离、查询改写开关与兜底、
角标序号提取、媒体端点鉴权（无 token / 坏 token / 登录 JWT 均拒）与 Range 206/越界 404。

`tests/test_rag_conversations.py`：首条消息建会话并落库、刷新后按会话读消息、
无命中与检索失败状态、重复消息 409、重新生成不新增 user 消息、重新生成失败恢复
原回答、同一会话并发发送 409、停止状态落盘、会话列表/重命名/软删除、归属隔离、
查询改写实际用于检索并落库、旧无状态端点已移除。

前端 `components/rag-chat/__tests__/`：角标渲染与 1-based 下标对齐、
行内代码 `[1]` 不被误渲染、越界编号保持字面、默认知识库自动选中、无库时禁用提问。
