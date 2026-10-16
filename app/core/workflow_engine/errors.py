"""
工作流错误分类体系（可观测性核心）。

任何节点失败都会被归类为一个稳定错误码（error_code），附带：
- message:    用户可读的简明错误提示（不含堆栈噪音）
- suggestion: 针对性的排错建议（前端诊断 Tab 直接展示）
- stack_trace: 完整后端异常堆栈（排错用）
- detail:     结构化上下文（如缺失的变量引用、HTTP 状态码、模型名等）

stack_trace **会落库并对同租户成员可见**，所以统一经 redaction 掩码凭据、
截断超长内容后再交给上层（见 redaction 模块与安全审计 #10）。
"""
import re
import traceback
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from app.core.workflow_engine.redaction import redact_stack
from app.core.workflow_engine.variables import VariableResolutionError


def _extract_status(text: str) -> Optional[int]:
    m = re.search(r"\b([1-5]\d{2})\b", text or "")
    return int(m.group(1)) if m else None


class ErrorCode:
    VARIABLE_NOT_FOUND = "VARIABLE_NOT_FOUND"
    VARIABLE_TYPE_MISMATCH = "VARIABLE_TYPE_MISMATCH"
    NODE_TIMEOUT = "NODE_TIMEOUT"
    HTTP_TIMEOUT = "HTTP_TIMEOUT"
    HTTP_CONNECTION_ERROR = "HTTP_CONNECTION_ERROR"
    HTTP_UPSTREAM_ERROR = "HTTP_UPSTREAM_ERROR"
    HTTP_INVALID_REQUEST = "HTTP_INVALID_REQUEST"
    LLM_API_ERROR = "LLM_API_ERROR"
    LLM_EMPTY_RESPONSE = "LLM_EMPTY_RESPONSE"
    LLM_CONFIG_ERROR = "LLM_CONFIG_ERROR"
    PYTHON_SYNTAX_ERROR = "PYTHON_SYNTAX_ERROR"
    CODE_RUNTIME_ERROR = "CODE_RUNTIME_ERROR"
    CODE_OUTPUT_ERROR = "CODE_OUTPUT_ERROR"
    CONDITION_EVAL_FAILED = "CONDITION_EVAL_FAILED"
    AGGREGATOR_NO_MATCH = "AGGREGATOR_NO_MATCH"
    TEMPLATE_SYNTAX_ERROR = "TEMPLATE_SYNTAX_ERROR"
    TEMPLATE_RENDER_ERROR = "TEMPLATE_RENDER_ERROR"
    KNOWLEDGE_BASE_NOT_FOUND = "KNOWLEDGE_BASE_NOT_FOUND"
    RETRIEVAL_ERROR = "RETRIEVAL_ERROR"
    START_INPUT_INVALID = "START_INPUT_INVALID"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    # ---- Milestone 2：节点生态扩充 ----
    ITERATION_INPUT_NOT_LIST = "ITERATION_INPUT_NOT_LIST"
    ITERATION_TIMEOUT = "ITERATION_TIMEOUT"
    SUBGRAPH_EXECUTION_FAILED = "SUBGRAPH_EXECUTION_FAILED"
    CLASSIFICATION_PARSE_FAILED = "CLASSIFICATION_PARSE_FAILED"
    NO_MATCHED_CATEGORY = "NO_MATCHED_CATEGORY"
    EXTRACTION_SCHEMA_MISMATCH = "EXTRACTION_SCHEMA_MISMATCH"
    REQUIRED_PARAM_MISSING = "REQUIRED_PARAM_MISSING"
    DOCUMENT_PARSE_ERROR = "DOCUMENT_PARSE_ERROR"
    UNSUPPORTED_FILE_TYPE = "UNSUPPORTED_FILE_TYPE"
    FILE_DOWNLOAD_TIMEOUT = "FILE_DOWNLOAD_TIMEOUT"
    TOOL_AUTH_FAILED = "TOOL_AUTH_FAILED"
    TOOL_TIMEOUT_ERROR = "TOOL_TIMEOUT_ERROR"
    TOOL_RESPONSE_PARSE_ERROR = "TOOL_RESPONSE_PARSE_ERROR"
    #: 工具请求本身不合法（URL 格式 / Method+Body 组合 / 私网被拦等），
    #: 与 HTTP 节点的 HTTP_INVALID_REQUEST 同口径（审计 B1）
    TOOL_INVALID_REQUEST = "TOOL_INVALID_REQUEST"
    VARIABLE_ASSIGN_TARGET_NOT_DECLARED = "VARIABLE_ASSIGN_TARGET_NOT_DECLARED"
    LIST_OPERATOR_INPUT_NOT_LIST = "LIST_OPERATOR_INPUT_NOT_LIST"
    #: 列表操作拆分出的两个独立语义（审计 B2）：过滤运算符不支持 / 排序类型不可比较
    LIST_OPERATOR_UNSUPPORTED_OPERATOR = "LIST_OPERATOR_UNSUPPORTED_OPERATOR"
    LIST_OPERATOR_SORT_TYPE_ERROR = "LIST_OPERATOR_SORT_TYPE_ERROR"
    #: 节点被管理员停用（如安全敏感的 code 节点，见 WORKFLOW_CODE_NODE_ENABLED）
    NODE_DISABLED = "NODE_DISABLED"


#: 重试无意义的错误码：确定性「配置 / 参数 / 语法 / 结构」错误，重试多少次都不会自己变对，
#: 重试只会放大故障面（尤其是工具 / HTTP 这种有副作用的调用）。native 与 langgraph
#: 两个引擎都从这里取，**只维护这一份**，避免双名单漂移（审计 A4）。
NON_RETRYABLE_CODES: frozenset[str] = frozenset({
    ErrorCode.VARIABLE_NOT_FOUND,
    ErrorCode.PYTHON_SYNTAX_ERROR,
    ErrorCode.START_INPUT_INVALID,
    ErrorCode.LLM_CONFIG_ERROR,
    ErrorCode.HTTP_INVALID_REQUEST,
    ErrorCode.KNOWLEDGE_BASE_NOT_FOUND,
    # 以下为 2026-10-14 审计补充的确定性错误（不再无谓重试）
    ErrorCode.TOOL_AUTH_FAILED,
    ErrorCode.TOOL_INVALID_REQUEST,
    ErrorCode.UNSUPPORTED_FILE_TYPE,
    ErrorCode.NODE_DISABLED,
    ErrorCode.VARIABLE_ASSIGN_TARGET_NOT_DECLARED,
    ErrorCode.TEMPLATE_SYNTAX_ERROR,
    ErrorCode.CODE_OUTPUT_ERROR,
    ErrorCode.LIST_OPERATOR_INPUT_NOT_LIST,
    ErrorCode.LIST_OPERATOR_UNSUPPORTED_OPERATOR,
    ErrorCode.LIST_OPERATOR_SORT_TYPE_ERROR,
})


class ClassifiedError(Exception):
    """执行器主动抛出的预分类错误：classify() 直接采信其 code/suggestion。"""

    def __init__(self, code: str, message: str, suggestion: str = "", detail: Optional[dict] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.suggestion = suggestion
        self.detail = detail or {}


@dataclass
class ErrorInfo:
    """一次节点失败的完整诊断。"""

    code: str
    message: str
    suggestion: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    stack_trace: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "error_message": self.message,
            "error_suggestion": self.suggestion,
            "error_detail": self.detail,
            "stack_trace": self.stack_trace,
        }


def capture_stack(exc: BaseException) -> str:
    """异常 -> 可落库的堆栈文本。

    这里是**唯一**的堆栈出口（classify 与 runner.test_node 都用它），所以脱敏
    只做一次：掩码凭据样式片段并限制长度，避免把明文密钥写进所有人都能读的
    运行记录（安全审计 #10）。服务端自己的 `log.exception` 不受影响，排错时
    仍能在日志里看到原始堆栈。
    """
    return redact_stack("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))


def classify(exc: BaseException, node_type: str = "") -> ErrorInfo:
    """把任意异常归类为 ErrorInfo。按 异常类型 -> 节点类型 两级分发。"""
    stack = capture_stack(exc)

    # ---------- 执行器预分类（最高优先级） ----------
    if isinstance(exc, ClassifiedError):
        return ErrorInfo(
            code=exc.code,
            message=exc.message,
            suggestion=exc.suggestion,
            detail=exc.detail,
            stack_trace=stack,
        )

    # ---------- 跨节点通用 ----------
    if isinstance(exc, VariableResolutionError):
        return ErrorInfo(
            code=ErrorCode.VARIABLE_NOT_FOUND,
            message=str(exc),
            suggestion=(
                "检查引用语法是否为 {{#节点ID.变量名#}}；"
                "确认上游节点确实输出了该变量（在调试面板查看上游输出），"
                "以及该上游节点是否可能被条件分支跳过——被跳过分支的下游应改用变量聚合节点兜底。"
            ),
            detail={"ref": getattr(exc, "ref", None)},
            stack_trace=stack,
        )
    if isinstance(exc, TimeoutError):
        return ErrorInfo(
            code=ErrorCode.NODE_TIMEOUT,
            message=str(exc) or "节点执行超时",
            suggestion="增大节点 timeout 配置，或拆分/优化节点逻辑；代码节点可把长任务改为异步处理。",
            stack_trace=stack,
        )
    if isinstance(exc, SyntaxError):
        return ErrorInfo(
            code=ErrorCode.PYTHON_SYNTAX_ERROR,
            message=f"Python 代码语法错误：{exc.msg}（第 {exc.lineno} 行）",
            suggestion="在代码节点中检查标红行附近的语法：括号/冒号/缩进/中英文符号。",
            detail={"lineno": exc.lineno, "offset": exc.offset},
            stack_trace=stack,
        )

    # ---------- HTTP 节点 ----------
    if isinstance(exc, httpx.TimeoutException):
        return ErrorInfo(
            code=ErrorCode.HTTP_TIMEOUT,
            message=f"HTTP 请求超时：{exc}",
            suggestion="检查目标接口的响应速度；增大节点 timeout；对慢接口考虑上游加重试或降级。",
            stack_trace=stack,
        )
    if isinstance(exc, httpx.ConnectError):
        return ErrorInfo(
            code=ErrorCode.HTTP_CONNECTION_ERROR,
            message=f"无法建立连接：{exc}",
            suggestion="确认目标主机可达、DNS 正确；若为内网地址需设置 URL_ALLOW_PRIVATE_HOSTS=true。",
            stack_trace=stack,
        )
    if isinstance(exc, httpx.HTTPError):
        return ErrorInfo(
            code=ErrorCode.HTTP_CONNECTION_ERROR,
            message=f"HTTP 请求失败：{exc}",
            suggestion="检查 URL 与网络配置。",
            stack_trace=stack,
        )

    # ---------- LLM 节点 ----------
    if node_type == "llm" and isinstance(exc, ValueError) and (
        "API Key" in str(exc) or "API 地址" in str(exc) or "未配置模型" in str(exc)
    ):
        return ErrorInfo(
            code=ErrorCode.LLM_CONFIG_ERROR,
            message=str(exc),
            suggestion="在节点中补全 provider/model/api_key/api_base，或配置服务端 VLM_{厂商}_API_KEY 环境变量。",
            stack_trace=stack,
        )
    if node_type == "llm" and isinstance(exc, RuntimeError) and "LLM 接口返回" in str(exc):
        return ErrorInfo(
            code=ErrorCode.LLM_API_ERROR,
            message=str(exc),
            suggestion=(
                "401/403：检查 API Key；429：降低频率或换模型；"
                "5xx：上游模型服务异常，可开启节点重试；"
                "同时确认 provider/model/api_base 三项配置正确。"
            ),
            detail={"status": _extract_status(str(exc))},
            stack_trace=stack,
        )
    if node_type == "http_request" and isinstance(exc, RuntimeError) and "HTTP 接口返回" in str(exc):
        return ErrorInfo(
            code=ErrorCode.HTTP_UPSTREAM_ERROR,
            message=str(exc),
            suggestion=(
                "5xx：目标服务异常，可开启节点 max_retries 重试；"
                "4xx：检查鉴权/参数；若业务上需要拿到错误响应体，"
                "打开节点开关 ignore_errors（失败不再中断流程）。"
            ),
            detail={"status": _extract_status(str(exc))},
            stack_trace=stack,
        )
    if node_type == "http_request" and isinstance(exc, ValueError):
        return ErrorInfo(
            code=ErrorCode.HTTP_INVALID_REQUEST,
            message=str(exc),
            suggestion="检查 URL 格式、Method 与 Body 类型组合是否合法。",
            stack_trace=stack,
        )
    if node_type == "tool_call" and isinstance(exc, ValueError):
        # 工具节点「请求本身不合法」的 ValueError：URL 非法、SSRF 防护拦下私网地址、
        # 非法头等。与 HTTP 节点的 HTTP_INVALID_REQUEST 同口径，用独立的
        # TOOL_INVALID_REQUEST，而不是 TOOL_RESPONSE_PARSE_ERROR（后者是「响应解析」语义）。
        return ErrorInfo(
            code=ErrorCode.TOOL_INVALID_REQUEST,
            message=str(exc),
            suggestion=(
                "检查工具 URL 格式、Method 与 Body 类型组合；"
                "内网工具需设置环境变量 URL_ALLOW_PRIVATE_HOSTS=true。"
            ),
            stack_trace=stack,
        )

    # ---------- 代码节点 ----------
    if node_type == "code" and isinstance(exc, RuntimeError):
        text = str(exc)
        if not text:
            text = f"{type(exc).__name__}（该异常没有提供错误描述，请展开堆栈定位）"
        if text.startswith("沙箱") or "退出" in text or "沙箱异常" in text:
            return ErrorInfo(
                code=ErrorCode.CODE_RUNTIME_ERROR,
                message=text,
                suggestion="查看节点日志中的 stderr 片段定位崩溃原因。",
                stack_trace=stack,
            )
        return ErrorInfo(
            code=ErrorCode.CODE_RUNTIME_ERROR,
            message=text,
            suggestion="根据错误信息检查 main(variables) 函数逻辑；注意 variables 的键名与配置一致。",
            stack_trace=stack,
        )

    # ---------- 按节点类型的兜底 ----------
    suggestions = {
        "if_else": (
            "检查条件表达式：左值引用是否存在、运算符是否适用于该类型"
            "（如对 None 做大小比较会失败）。"
        ),
        "variable_aggregator": (
            "所有候选变量都为空时聚合失败；增加一个字面量兜底项，"
            "或检查上游分支是否被全部跳过。"
        ),
        "template": "检查 Jinja2 语法与变量名是否与配置一致。",
        "start": "运行输入不满足开始节点声明：检查必填项与类型。",
    }
    if node_type == "if_else" and isinstance(exc, (ValueError, TypeError)):
        return ErrorInfo(
            code=ErrorCode.CONDITION_EVAL_FAILED,
            message=str(exc),
            suggestion=suggestions["if_else"],
            stack_trace=stack,
        )
    if node_type == "variable_aggregator" and isinstance(exc, ValueError):
        return ErrorInfo(
            code=ErrorCode.AGGREGATOR_NO_MATCH,
            message=str(exc),
            suggestion=suggestions["variable_aggregator"],
            stack_trace=stack,
        )
    if node_type == "template" and isinstance(exc, ValueError):
        msg = str(exc)
        code = ErrorCode.TEMPLATE_SYNTAX_ERROR if "语法" in msg or "syntax" in msg.lower() else ErrorCode.TEMPLATE_RENDER_ERROR
        return ErrorInfo(
            code=code,
            message=msg,
            suggestion=(
                "TEMPLATE_SYNTAX_ERROR：检查 Jinja2 表达式闭合（{{ }}、{% %}）；"
                "TEMPLATE_RENDER_ERROR：检查变量名是否与配置一致、过滤器是否适用于该类型。"
            ),
            stack_trace=stack,
        )
    if node_type == "start" and isinstance(exc, ValueError):
        return ErrorInfo(
            code=ErrorCode.START_INPUT_INVALID,
            message=str(exc),
            suggestion=suggestions["start"],
            stack_trace=stack,
        )
    if node_type == "knowledge_retrieval" and isinstance(exc, ValueError):
        return ErrorInfo(
            code=ErrorCode.KNOWLEDGE_BASE_NOT_FOUND,
            message=str(exc),
            suggestion="确认知识库 ID 存在且未删除（可在知识中心查看）。",
            stack_trace=stack,
        )
    if node_type == "knowledge_retrieval":
        return ErrorInfo(
            code=ErrorCode.RETRIEVAL_ERROR,
            message=str(exc),
            suggestion="检查向量模型与 Milvus 服务是否可用（知识中心的检索自检）。",
            stack_trace=stack,
        )

    return ErrorInfo(
        code=ErrorCode.INTERNAL_ERROR,
        message=f"{type(exc).__name__}: {exc}",
        suggestion="查看完整堆栈定位；如持续出现请联系平台维护者。",
        stack_trace=stack,
    )


def node_default_suggestion(node_type: str) -> str:
    return {
        "llm": "检查模型配置与密钥；查看上游提示词是否过长。",
        "code": "检查 main(variables) 逻辑与输入变量映射。",
        "http_request": "检查 URL/参数/超时设置。",
    }.get(node_type, "")


def format_node_failure(title: str, info: ErrorInfo) -> str:
    """运行级失败正文（GraphEngine 与 LangGraphEngine 共用，避免双引擎文案漂移）。

    正文只写用户能看懂的信息：节点标题（画布上显示的名字）+ 失败原因。
    错误码走 error_code 字段、节点定位走 error_node_id 字段，都不拼进正文 ——
    CODE_RUNTIME_ERROR 是开发者查文档用的机器码，code_1 这类图内 ID 画布上
    根本不显示，用户拿着它在画布上找不到节点。
    """
    return f"节点「{title}」执行失败：{info.message}"
