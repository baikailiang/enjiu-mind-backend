# 内容总结与核心知识点提炼

导入任务完成解析与向量化后，后置任务用大模型为每份文档 / 音视频 / 图片 OCR
生成「内容摘要」与「核心知识点列表」，写进 `knowledge_import_tasks` 的两个
可空列。**整条链路独立兜底：大模型没配、调用失败、返回坏 JSON，都只记日志
与 `result_json["summary"]` 状态，绝不影响任务的解析与向量化成功状态。**

## 数据模型

- `knowledge_import_tasks.summary`（TEXT NULL）：摘要正文。
- `knowledge_import_tasks.key_points`（TEXT NULL）：JSON 字符串数组；ORM 的
  `key_points` property 对空值 / 脏 JSON / 非数组一律返回空列表（历史旧数据
  不报错）。
- 迁移 `0020_add_task_summary`（幂等，列已存在时跳过）。
- 状态摘要 `result_json["summary"] = {status: built|failed|skipped,
  key_point_count, model?, error?}`；旧任务没有该键。

## 执行链路

`import_task_service.process_task` 成功路径内：向量化 → **总结**（阶段
`summarizing`，进度 88）→ 知识图谱（可选）→ 成功回写。正文统一取
`ParseResult.markdown`（文档解析正文 / 音视频转写文稿 / 图片 OCR 文本），
无需按类型分叉。两层 try/except（`summary_service` 内部 + `_summarize_document`
外层）确保任何异常不可能传导到主流程。

`app/services/summary_service.py`：
- 凭据与 RAG 作答同源（模型中心「深度思考」，经
  `rag_chat_service.resolve_chat_llm`）；无可用记录 → **skipped**（环境未就绪
  不算失败）。
- 结构化 Prompt 强制 JSON 输出；解析容错（剥代码块 / 截取花括号）+ 失败重试。
- 输入截断（`SUMMARY_MAX_INPUT_CHARS`）、摘要 1200 字 / 单条知识点 200 字 /
  条数上限（`SUMMARY_MAX_KEY_POINTS`）防跑飞。
- 任务重跑未生成时清空旧列，避免「新内容配旧总结」。

## API

列表接口（`ImportTask` schema）与详情接口（`ImportTaskResultDetail`）均返回
`summary / key_points / summary_status / summary_error`；详情为实时查询，
弹窗打开时总能取到生成完成后的最新值。

## 前端

- 任务列表：行点击（已完成任务）直接打开结果详情；运行中阶段显示
  「生成内容总结」。
- 结果详情弹窗新增「内容总结」区块：摘要 + 编号知识点列表；失败显示 amber
  提示（不影响导入）；跳过 / 旧任务显示灰字说明或整节省略。

## 测试

`tests/test_summary_service.py`（19 个）：JSON 容错解析、清洗与截断、
成功 / 重试 / 失败 / 跳过路径、输入截断、流水线接入（写列、失败清旧值、
双层兜底不抛异常）、`result_json` 新旧格式兼容、`key_points` property 脏数据
容错。
