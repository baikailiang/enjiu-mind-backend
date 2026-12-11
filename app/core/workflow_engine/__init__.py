"""
工作流引擎的共享执行件。

工作流业务功能已移除，这里只保留被聊天、知识库、协作与沙箱复用的模块：
LLM 调用（executors/llm.py）、文档解析（executors/document.py）、
SSRF 守卫（executors/http.py）以及它们依赖的错误类型。
"""
