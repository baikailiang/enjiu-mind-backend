"""知识总结 / 知识图解 / 思维导图：按需生成的后置 LLM 产物。

与知识概览（导入时自动生成、写进 summary 列）不同，这三种产物**不在解析阶段生成**：
它们体积大、耗 Token 多，而且不是每个文档都需要看。改为在结果详情里由用户手动触发，
生成一次后落库缓存（存在 result_json.artifacts 下），之后直接读缓存、不再调模型。

三种产物共用一套同步 LLM 调用（`summary_service.chat_text`）与同一套重试/兜底语义，
只有 System Prompt 与输出清洗不同：
- 知识总结：结构化 Markdown（分节 + 表格），信息密度优先
- 知识图解：Mermaid flowchart，梳理要素与它们之间的关系
- 思维导图：Mermaid mindmap，梳理层级

Mermaid 两种产物的清洗是重点：模型很容易带上 ```mermaid 围栏、或者在正文前后
写一句「以下是…」。渲染器对首行指令很敏感，所以这里要把它剥干净并补上缺的指令，
否则前端拿到就是一张报错图。
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.config import settings
from app.services.summary_service import (
    SUMMARY_STATUS_BUILT,
    SUMMARY_STATUS_FAILED,
    SUMMARY_STATUS_SKIPPED,
    chat_text,
)

log = logging.getLogger(__name__)

ARTIFACT_SUMMARY = "summary"
ARTIFACT_DIAGRAM = "diagram"
ARTIFACT_MINDMAP = "mindmap"
ARTIFACT_KINDS: tuple[str, ...] = (ARTIFACT_SUMMARY, ARTIFACT_DIAGRAM, ARTIFACT_MINDMAP)

# 中文名，写日志与报错信息用
ARTIFACT_LABELS = {
    ARTIFACT_SUMMARY: "知识总结",
    ARTIFACT_DIAGRAM: "知识图解",
    ARTIFACT_MINDMAP: "思维导图",
}

# 产物内容上限（字符）：够长到能放下完整总结，又不至于把 result_json 撑爆
MAX_ARTIFACT_CHARS = 12000
# 输入正文上限比概览放宽——总结/图解要吃下更多细节
MAX_ARTIFACT_INPUT_CHARS = 20000


# ── Prompt ──────────────────────────────────────────────────────────────────

_SUMMARY_PROMPT = """你是顶级企业知识库（对标腾讯乐享 / Work Buddy）的内容策展专家。阅读给定正文，产出一份**结构化知识总结**。

只输出 Markdown 正文，不要任何解释文字，不要用 ``` 围栏包裹整体。
全部用简体中文；正文里的专有名词、代码、公式、型号保留原文。

【结构】按下面的骨架写，材料没有的环节就跳过，不要硬凑：
1. 首行一句「知识总结：<这份材料到底讲了什么>」，20-40 字，是结论不是标题复述。
2. 用「一、」「二、」「三、」分节，每节一个 4-8 字的小标题（如「漏洞基本信息」「身份认证绕过」）。
   每节下用无序列表列 2-5 条要点，**每条要点必须带具体事实**：数字、版本号、接口路径、
   参数名、文件名、时间点、专有名词。禁止「介绍了相关方法」这种没有信息量的条目。
3. 涉及并列对比（多种类型 / 多个方案 / 多个后果）时，用 Markdown 表格呈现，列名写清楚。
4. 结尾用一句「提示：…」给出这份材料最值得注意的一点或最该采取的行动。

【硬要求】
- 每个分句都要带新信息。禁止「非常重要」「值得关注」「内容丰富」这类评价。
- 数字、路径、参数只能来自正文，绝不编造。正文没有就换成具体功能名、场景名。
- 不要复述原文段落，要重新组织成「结论先行」的清单。
- 篇幅 800-1500 字。宁可短而实，不要长而空。"""

_DIAGRAM_PROMPT = """你是顶级企业知识库（对标腾讯乐享 / Work Buddy）的内容策展专家。阅读给定正文，产出一张 **Mermaid flowchart 知识图解**。

只输出 Mermaid 源码本身，不要 ```mermaid 围栏，不要任何解释文字。

【图的内容】把正文里的**要素与关系**画出来：
- 节点是实体：系统模块、攻击面、漏洞类型、角色、流程步骤、数据类型。
- 边是关系：导致、绕过、影响、依赖、流向、包含。
- 分层组织：最上层是主题，中间是分类，最下层是具体项与后果。
- 6-16 个节点为宜。节点太多就合并同类项，图不是清单。

【Mermaid 语法硬要求】（写错会导致渲染失败，务必逐条遵守）
- 第一行必须是 `flowchart TD`（或 `flowchart LR`）。
- **所有节点标签必须用双引号包起来**，形如 `A["身份认证绕过"]`。标签里出现括号、冒号、
  斜杠、逗号、加号等符号时，不加引号必然报错。
- 标签用 4-12 字的中文短语，不要写整句话，不要换行，不要用 <br>。
- 节点 id 用 A、B、C 这类短标识，不要用中文当 id。
- 边上的说明用 `-->|"说明"|` 形式，说明不超过 6 字；不需要说明就写 `-->`。
- 不要写 `style`、`classDef`、`click`、`subgraph` 之外的复杂语法，不要写注释。
- 不要输出 Markdown 代码块标记。"""

_MINDMAP_PROMPT = """你是顶级企业知识库（对标腾讯乐享 / Work Buddy）的内容策展专家。阅读给定正文，产出一张 **Mermaid mindmap 思维导图**。

只输出 Mermaid 源码本身，不要 ```mermaid 围栏，不要任何解释文字。

【图的内容】按**层级**梳理正文的知识脉络：
- 根节点是这份材料的主题。
- 一级分支 3-6 个，是并列的主要板块。
- 每个一级分支下 2-5 个二级节点，必要时再下钻一层。层级最多 4 层。
- 节点文字是名词短语（4-12 字），不是句子。同一层级的节点要互斥、不重叠。

【Mermaid 语法硬要求】（写错会导致渲染失败，务必逐条遵守）
- 第一行必须是 `mindmap`。
- 根节点用 `root((主题))` 形式。
- 子节点靠**缩进**表达层级，每层缩进 2 个空格，不要用 Tab。
- **节点文字里绝对不能出现这些符号：括号 () （）、方括号 [] 【】、花括号 {}、引号、
  冒号、分号、竖线 |、井号 #、箭头 -->。** 需要表达「A 与 B」就直接写「A 与 B」，
  不要写「A（B）」。
- 一行一个节点，不要换行，不要写整句话。
- 不要输出 Markdown 代码块标记。"""

_PROMPTS = {
    ARTIFACT_SUMMARY: _SUMMARY_PROMPT,
    ARTIFACT_DIAGRAM: _DIAGRAM_PROMPT,
    ARTIFACT_MINDMAP: _MINDMAP_PROMPT,
}


@dataclass
class ArtifactOutcome:
    """一次按需生成的产物结果。to_dict() 直接写进 result_json.artifacts[kind]。"""

    kind: str
    status: str
    content: str = ""
    model: str = ""
    generated_at: str = ""
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"status": self.status}
        if self.content:
            data["content"] = self.content
        if self.model:
            data["model"] = self.model
        if self.generated_at:
            data["generated_at"] = self.generated_at
        if self.error:
            data["error"] = self.error[:500]
        return data


# ── 输出清洗 ────────────────────────────────────────────────────────────────


def _strip_fence(text: str) -> str:
    """剥掉 ```mermaid / ``` 围栏与首尾空白。

    模型十次里有三次会自己套一层围栏，直接丢给渲染器就是一张报错图。
    """
    body = (text or "").strip()
    fenced = re.search(r"```(?:mermaid|markdown|md)?\s*(.+?)\s*```", body, re.DOTALL)
    if fenced:
        body = fenced.group(1).strip()
    return body


def _clean_markdown(text: str) -> str:
    """知识总结：剥围栏、限长，去掉模型爱加的开场白。"""
    body = _strip_fence(text)
    # 「好的，以下是…」这类开场白：只在首行且很短时才砍，避免误伤正常标题
    first_line, _, rest = body.partition("\n")
    if rest and len(first_line) <= 40 and re.search(
        r"^(好的|以下|下面|这是|根据)", first_line
    ):
        body = rest.strip()
    if len(body) > MAX_ARTIFACT_CHARS:
        body = body[:MAX_ARTIFACT_CHARS].rstrip() + "…"
    return body


def _clean_diagram(text: str) -> str:
    """知识图解：剥围栏、丢掉图定义之前的废话、确保首行是 flowchart 指令。"""
    body = _strip_fence(text)
    lines = [line for line in body.split("\n")]
    # 找到第一行以 flowchart / graph 开头的行，把它之前的解释文字全丢掉
    start = next(
        (i for i, line in enumerate(lines)
         if re.match(r"^\s*(flowchart|graph)\b", line)),
        None,
    )
    if start is None:
        # 模型没写指令头（只给了节点定义）：补一个，别让整张图白费
        body = "flowchart TD\n" + body
    elif start > 0:
        body = "\n".join(lines[start:])
    if len(body) > MAX_ARTIFACT_CHARS:
        body = body[:MAX_ARTIFACT_CHARS].rstrip()
    return body.strip()


def _clean_mindmap(text: str) -> str:
    """思维导图：剥围栏、确保首行是 mindmap，并把 Tab 缩进换成空格。

    Mermaid 的 mindmap 靠缩进定层级，混用 Tab 会让层级错乱甚至解析失败。
    """
    body = _strip_fence(text)
    body = body.replace("\t", "  ")
    lines = body.split("\n")
    start = next(
        (i for i, line in enumerate(lines) if re.match(r"^\s*mindmap\b", line)),
        None,
    )
    if start is None:
        body = "mindmap\n" + body
    elif start > 0:
        body = "\n".join(lines[start:])
    if len(body) > MAX_ARTIFACT_CHARS:
        body = body[:MAX_ARTIFACT_CHARS].rstrip()
    return body.strip()


_CLEANERS = {
    ARTIFACT_SUMMARY: _clean_markdown,
    ARTIFACT_DIAGRAM: _clean_diagram,
    ARTIFACT_MINDMAP: _clean_mindmap,
}


# ── 缓存读写（存 result_json.artifacts） ────────────────────────────────────


def read_artifacts(task: Any) -> dict[str, Any]:
    """读出任务已生成的全部产物；脏数据一律当没有。"""
    try:
        data = json.loads(task.result_json) if task.result_json else None
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    artifacts = data.get("artifacts")
    return artifacts if isinstance(artifacts, dict) else {}


def read_cached(task: Any, kind: str) -> Optional[dict[str, Any]]:
    """取某一种产物的缓存；只有生成成功过的才算数。

    失败/空的记录不算缓存——否则用户点一次失败就再也生成不出来了。
    """
    cached = read_artifacts(task).get(kind)
    if isinstance(cached, dict) and cached.get("status") == SUMMARY_STATUS_BUILT \
            and cached.get("content"):
        return cached
    return None


def store_artifact(task: Any, outcome: ArtifactOutcome) -> None:
    """把产物写回 result_json.artifacts[kind]，其余键原样保留。"""
    try:
        data = json.loads(task.result_json) if task.result_json else {}
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    artifacts = data.get("artifacts")
    if not isinstance(artifacts, dict):
        artifacts = {}
    artifacts[outcome.kind] = outcome.to_dict()
    data["artifacts"] = artifacts
    task.result_json = json.dumps(data, ensure_ascii=False)


# ── 思考深度（阿里云百炼 / DashScope 口径） ─────────────────────────────────

# 依据官方文档「qwen-api-via-dashscope」：
# - enable_thinking：混合思考模型是否开启思考；开启后思考内容走 reasoning_content
# - thinking_budget：思维链最大 Token 数。qwen3.8 的档位映射是
#   0~4096 → low、4097~16384 → medium、16385~262144 → xhigh
# - qwen3.8 系列**不能同时**传 reasoning_effort 与 thinking_budget，
#   这里统一用 thinking_budget（覆盖面更广，kimi-k3 除外）
#
# **默认关闭思考**：qwen3.8-max 的 reasoning_effort 默认是 xhigh（思维链上限
# 262144 token），知识总结这种「照着正文重新组织」的活儿根本不需要推理，
# 开着只会让用户对着转圈等好几分钟。要更严谨可以手动调到快速/标准/深度。
THINKING_LEVELS: dict[str, dict[str, Any]] = {
    "off": {"enable_thinking": False},
    "fast": {"enable_thinking": True, "thinking_budget": 4096},
    "normal": {"enable_thinking": True, "thinking_budget": 16384},
    "deep": {"enable_thinking": True, "thinking_budget": 65536},
}
THINKING_DEFAULT = "off"


def thinking_body(level: Optional[str]) -> Optional[dict[str, Any]]:
    """把思考深度档位翻译成厂商生成参数；未知档位按默认档处理。"""
    return THINKING_LEVELS.get(level or THINKING_DEFAULT, THINKING_LEVELS[THINKING_DEFAULT])


# ── 供流式端点复用的小工具 ──────────────────────────────────────────────────


def build_messages(filename: str, markdown: str, kind: str) -> list[dict]:
    """组装某一类产物的对话消息。流式与非流式共用同一套 Prompt 与输入截断。"""
    body = (markdown or "").strip()
    if len(body) > MAX_ARTIFACT_INPUT_CHARS:
        body = body[:MAX_ARTIFACT_INPUT_CHARS]
    return [
        {"role": "system", "content": _PROMPTS[kind]},
        {"role": "user", "content": f"【文件名】{filename}\n\n【正文】\n{body}"},
    ]


def clean_output(kind: str, raw: str) -> str:
    """清洗模型原始输出（剥围栏、补 Mermaid 指令头、限长）。"""
    cleaner = _CLEANERS.get(kind)
    return cleaner(raw) if cleaner else (raw or "").strip()


def resolve_llm(db: Session, model_id: Optional[int] = None) -> Any:
    """解析作答模型；模型中心没配就抛异常，由调用方转成 skipped。

    给了 model_id 就用模型中心里那一条「深度思考」记录（用户在弹窗里选的），
    否则沿用默认记录 —— 与 RAG 问答同源，不另起一套选择规则。
    """
    if model_id is None:
        from app.services.rag_chat_service import resolve_chat_llm

        return resolve_chat_llm(db)

    from app.core.workflow_engine.executors.llm import LlmConfig
    from app.models.ai_model import MODEL_TYPE_LLM, AiModel
    from app.services import vlm_client

    record = db.get(AiModel, int(model_id))
    if record is None or record.model_type != MODEL_TYPE_LLM:
        raise RuntimeError(f"模型中心里找不到这条深度思考模型：id={model_id}")
    if not record.enabled:
        raise RuntimeError(f"模型「{record.name}」已停用，请到模型中心启用或换一个")
    vendor = vlm_client.resolve_vendor(
        record.vendor, model=record.model_name, record=record
    )
    if not vendor.is_ready:
        missing = "、".join(vlm_client.missing_settings(vendor))
        raise RuntimeError(
            f"模型中心登记的「{record.name}」不完整（缺 {missing}），请先在模型中心补全"
        )
    return LlmConfig(
        provider=vendor.key,
        model=vendor.model,
        api_base=vendor.api_base,
        api_key=vendor.api_key,
    )


# ── 生成 ────────────────────────────────────────────────────────────────────


def generate_artifact(
    db: Session,
    *,
    task_id: str,
    filename: str,
    markdown: str,
    kind: str,
) -> ArtifactOutcome:
    """按需生成一种产物。语义与知识概览一致：环境未就绪返回 skipped，
    生成失败返回 failed，都不抛异常。调用方负责缓存判定与落库。
    """
    label = ARTIFACT_LABELS.get(kind, kind)
    if kind not in _PROMPTS:
        return ArtifactOutcome(kind=kind, status=SUMMARY_STATUS_FAILED,
                               error=f"未知的产物类型：{kind}")

    body = (markdown or "").strip()
    if not body:
        return ArtifactOutcome(kind=kind, status=SUMMARY_STATUS_SKIPPED,
                               error="找不到可用的正文：解析产物已不在磁盘上")

    from app.services.rag_chat_service import resolve_chat_llm

    try:
        llm = resolve_chat_llm(db)
    except Exception as exc:  # noqa: BLE001 - 模型未配置属环境未就绪
        log.info("%s跳过（无可用大模型）：%s task_id=%s", label, exc, task_id)
        return ArtifactOutcome(kind=kind, status=SUMMARY_STATUS_SKIPPED,
                               error=f"未生成：{exc}")

    if len(body) > MAX_ARTIFACT_INPUT_CHARS:
        body = body[:MAX_ARTIFACT_INPUT_CHARS]
    messages = [
        {"role": "system", "content": _PROMPTS[kind]},
        {"role": "user", "content": f"【文件名】{filename}\n\n【正文】\n{body}"},
    ]

    cleaner = _CLEANERS[kind]
    last_error: Optional[Exception] = None
    for attempt in range(settings.SUMMARY_MAX_RETRIES + 1):
        try:
            reply = chat_text(
                messages, api_base=llm.api_base, api_key=llm.api_key, model=llm.model
            )
            content = cleaner(reply)
            if not content:
                raise ValueError(f"{label}生成结果为空")
            log.info("%s完成：%s task_id=%s 长度=%d", label, filename, task_id, len(content))
            return ArtifactOutcome(
                kind=kind,
                status=SUMMARY_STATUS_BUILT,
                content=content,
                model=llm.model,
                generated_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            )
        except (RuntimeError, ValueError) as exc:
            last_error = exc
            if attempt < settings.SUMMARY_MAX_RETRIES:
                time.sleep(1)

    log.warning("%s失败：task_id=%s 原因=%s", label, task_id, last_error)
    return ArtifactOutcome(
        kind=kind,
        status=SUMMARY_STATUS_FAILED,
        error=f"{type(last_error).__name__}: {last_error}" if last_error else "未知错误",
    )
