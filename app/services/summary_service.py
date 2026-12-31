"""知识概览生成：导入任务的 LLM 后置增强。

在 Celery worker 里由 `import_task_service` 于向量化成功之后调用。整条
链路独立兜底：大模型没配、调用失败、返回坏 JSON，都只记日志并返回
failed/skipped 结果，绝不影响任务的解析与向量化状态（红线约束）。

正文来源统一是 `ParseResult.markdown`——文档是解析正文，音视频是转写
文稿（深度模式下含画面描述），图片是 OCR 文本，对概览而言无需区分。

大模型凭据与 RAG 作答同源（模型中心「深度思考」记录，经
`rag_chat_service.resolve_chat_llm` 解析为 LlmConfig）；同步调用按地址
路由：百炼 / 智谱 / 火山端点走各自 SDK，其余走 OpenAI 兼容接口。
`chat_text` 同时被 `artifact_service` 复用（知识总结 / 知识图解 / 思维导图）。
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.services import dashscope_client, endpoint_router, volces_client, zhipu_client

log = logging.getLogger(__name__)

# 任务 result_json["summary"]["status"] 的取值
SUMMARY_STATUS_BUILT = "built"
SUMMARY_STATUS_FAILED = "failed"
SUMMARY_STATUS_SKIPPED = "skipped"

# 生成温度。概览属于高保真转述而非创作，温度必须压低：0.2 在「句式够自然」与
# 「不自行发挥」之间，比 0 更能写出通顺长句，比 0.5 以上明显少编数据。
# 三处 SDK 与 OpenAI 兼容分支共用这一个值，避免改一处漏一处。
SUMMARY_TEMPERATURE = 0.2

# 概览长度上限（字符）：防模型把概览写成全文
MAX_SUMMARY_CHARS = 1200

_PROMPT_MAX_KEY_POINTS = max(1, int(settings.SUMMARY_MAX_KEY_POINTS or 8))

_SYSTEM_PROMPT = """你是顶级企业知识库（对标腾讯乐享 / Work Buddy）的内容策展专家。阅读给定正文（可能是文档解析、音视频转写或图片 OCR 文本），产出「一段高密度概览 + 结构化核心知识点」。

只输出一个 JSON 对象，不要任何解释文字，不要 Markdown 代码块标记：
{
  "overview": "知识概览正文",
  "knowledge_points": [
    {"topic": "知识点主题", "core_concept": "一句话核心概念", "details": ["论据或细节", "论据或细节"]}
  ]
}
全部内容用简体中文书写；正文里的专有名词、代码、公式、型号保留原文。

【知识概览】200-350 字，一段紧凑的书面长句，不用列表、不用小标题。按下面的顺序推进，材料缺哪一环就跳过，不硬凑：
① 定位：这份材料是什么、讲什么（一句话带过）
② 底座：依托什么能力、方法、平台或体系
③ 量化：规模、增长倍数、版本号、时间点、数量级——正文里有数字必须写进去
④ 能力矩阵：具体功能名、模块名、能力边界
⑤ 价值场景：落到谁、在什么场景、得到什么结果

写法要求：
- 每个分句都要带新信息。禁止「非常重要」「值得关注」「内容丰富」这类不承载信息的评价。
- 用动词开头的产品语言，句式紧凑；禁止口语（如「接下来我们看看」）、设问、第一人称。
- 禁止「本文 / 这份资料将介绍…」式开场，直接给内容。
- 数字只能来自正文。正文没有数字时，用具体功能名、场景名、专有名词撑密度，绝不编造数字。
- 课程/教学类材料按「课程定位 → 内容主线 → 核心模块 → 实践配套 → 能力产出」推进。

标杆质感（这是要达到的样子，只学句式与信息密度，不要照抄内容）：
「这份 PPT 介绍了腾讯乐享 AI 知识库的核心能力与更新亮点。产品以安全稳定、激活私有知识价值为基础，提供可视化管理和灵活权限。版本焕新后，知识总量增长 50 倍，AI 问答调用量显著提升。新体验回归专注，新能力不止于文字问答，增强了对图片理解与表格数据的处理，支持多选知识域问答与场景化 AI 配置。新场景将静态文档转化为驱动组织成长的智能学习燃料，新速度实现毫秒级知识召回与秒级检索，旨在通过营销、客服、业务等知识库让知识触手可及。」
反面例子（出现这种写法即判定不合格）：
「本文介绍了一些内容，主要包含几个方面。第一部分讲了一些概念，第二部分讲了一些方法，整体比较全面，值得大家学习。」

【兜底】正文太短或没有实质内容时：overview 写「该资料内容较少，」+ 一句概括。

【knowledge_points】3-6 条（正文再长也不超过 8 条），按正文自身的逻辑顺序排列，每条：
- topic：8-15 字的主题短语（名词性，不带标点），是这一部分内容「叫什么」；
- core_concept：1-2 句说清这个主题「是什么 / 干什么用」，必须能脱离正文独立读懂；
- details：1-3 条具体论据（数字、功能名、步骤、结论），直接来自正文，不编造；
- 各条之间不重复、不互相包含；正文的边角内容宁可舍弃，只留主干。""".replace(
    "不超过 8 条", f"不超过 {_PROMPT_MAX_KEY_POINTS} 条"
)


@dataclass
class SummaryOutcome:
    """一次知识概览生成的结果。to_result() 直接写进任务 result_json 的 summary 键。"""

    status: str
    summary: str = ""
    model: str = ""
    error: Optional[str] = None

    def to_result(self) -> dict[str, Any]:
        data: dict[str, Any] = {"status": self.status}
        if self.model:
            data["model"] = self.model
        if self.error:
            data["error"] = self.error[:500]
        return data


@dataclass
class KnowledgePoint:
    """一条结构化知识点：主题 + 核心概念 + 论据。存储与展示都围绕这三层。"""

    topic: str = ""
    core_concept: str = ""
    details: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"topic": self.topic, "core_concept": self.core_concept, "details": self.details}

    def display_line(self) -> str:
        """拍平成一行（旧接口 / 简单列表展示用）：主题：概念——首条论据。"""
        parts = [f"{self.topic}：{self.core_concept}".rstrip("：")]
        if self.details:
            parts.append(self.details[0])
        return "——".join(parts)


@dataclass
class ParsedSummary:
    """parse_summary_json 的返回：概览段落 + 结构化知识点（可能为空）。"""

    overview: str = ""
    knowledge_points: list[KnowledgePoint] = field(default_factory=list)


def _clean_str(raw: Any, limit: int) -> str:
    """单字符串清洗：去空白、限长（截断加省略号）。"""
    text = str(raw or "").strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _parse_knowledge_points(raw: Any) -> list[KnowledgePoint]:
    """把模型输出的 knowledge_points 数组洗成 KnowledgePoint 列表。

    容错点：不是列表 / 元素不是字典 / 字段为空，都跳过或降级，绝不让一条
    脏数据把整个概览打挂。兼容旧格式（纯字符串数组）。
    """
    points: list[KnowledgePoint] = []
    if not isinstance(raw, list):
        return points
    for item in raw:
        if isinstance(item, str):
            text = _clean_str(item, 200)
            if text:
                points.append(KnowledgePoint(topic=text))
            continue
        if not isinstance(item, dict):
            continue
        topic = _clean_str(item.get("topic") or item.get("name"), 60)
        core = _clean_str(item.get("core_concept") or item.get("concept"), 400)
        details_raw = item.get("details")
        details = [
            _clean_str(d, 300) for d in (details_raw if isinstance(details_raw, list) else [])
        ]
        details = [d for d in details if d][:3]
        # topic 与 core 都空算无效条目；只有 topic 时保留（展示层仍可用）
        if topic or core:
            points.append(KnowledgePoint(topic=topic, core_concept=core, details=details))
    limit = int(settings.SUMMARY_MAX_KEY_POINTS or 0)
    return points[:limit] if limit > 0 else points


def parse_summary_json(text: str) -> ParsedSummary:
    """从模型回复里取出概览段落与结构化知识点。

    容错顺序：整体 JSON -> 剥 Markdown 代码块 -> 截取首 '{' 到末 '}'。
    兼容旧格式：{summary} / {overview, key_points:[str]}。overview 解析不出
    JSON 时抛 ValueError 由调用方重试；knowledge_points 尽力而为，坏数组
    只丢条目不报错。
    """
    raw = text.strip()
    candidates = [raw]
    fenced = re.search(r"```(?:json)?\s*(.+?)```", raw, re.DOTALL)
    if fenced:
        candidates.append(fenced.group(1).strip())
    first_brace, last_brace = raw.find("{"), raw.rfind("}")
    if first_brace >= 0 and last_brace > first_brace:
        candidates.append(raw[first_brace : last_brace + 1])

    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            overview = _clean_str(
                data.get("overview") or data.get("summary"), MAX_SUMMARY_CHARS)
            points = _parse_knowledge_points(
                data.get("knowledge_points") or data.get("key_points"))
            return ParsedSummary(overview=overview, knowledge_points=points)
    raise ValueError(f"概览输出不是合法 JSON：{raw[:200]}")


# ── LLM 同步调用（worker 是同步上下文） ────────────────────────────────────


def chat_text(
    messages: list[dict],
    *,
    api_base: str,
    api_key: str,
    model: str,
    extra_body: Optional[dict] = None,
) -> str:
    """一次同步对话调用，按地址路由（DashScope/智谱/火山 SDK 或 OpenAI 兼容）。

    `extra_body` 是厂商特有的生成参数（如关闭思考），直接并进请求体；
    不传则行为与原先完全一致。

    归属判定只做一次（`endpoint_router.classify`），不再串三个 probe：原来的
    写法里 dashscope 排第一，一旦判错后面两家永远轮不到，且判据散在多处。
    """
    ep = endpoint_router.classify(api_base)
    if ep.kind == endpoint_router.KIND_DASHSCOPE_NATIVE:
        text, _ = dashscope_client.text_generation(
            messages, model=model, api_key=api_key, api_base=api_base,
            temperature=SUMMARY_TEMPERATURE, extra_body=extra_body
        )
        return text
    if ep.kind == endpoint_router.KIND_ZHIPU:
        text, _ = zhipu_client.text_generation(
            messages, model=model, api_key=api_key, api_base=api_base,
            temperature=SUMMARY_TEMPERATURE, extra_body=extra_body
        )
        return text
    if ep.kind == endpoint_router.KIND_VOLCES:
        text, _ = volces_client.text_generation(
            messages, model=model, api_key=api_key, api_base=api_base,
            temperature=SUMMARY_TEMPERATURE, extra_body=extra_body
        )
        return text

    endpoint = api_base.rstrip("/") + "/chat/completions"
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "temperature": SUMMARY_TEMPERATURE,
    }
    if extra_body:
        body.update(extra_body)
    try:
        response = httpx.post(
            endpoint,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            json=body,
            timeout=settings.SUMMARY_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            f"总结模型返回 {exc.response.status_code}：{exc.response.text[:200]}"
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"总结模型不可达（{endpoint}）：{exc}") from exc
    except ValueError as exc:
        raise RuntimeError(f"总结模型返回的不是 JSON：{exc}") from exc

    choices = payload.get("choices") if isinstance(payload, dict) else None
    message = choices[0].get("message") if choices else None
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = "".join(
            str(item.get("text", ""))
            for item in content
            if isinstance(item, dict) and item.get("type") in (None, "text")
        )
    text = str(content or "").strip()
    if not text:
        raise RuntimeError("总结模型返回了空内容")
    return text


# ── 重试纠正 ────────────────────────────────────────────────────────────────

_JSON_REPAIR_HINT = (
    "上面的回复不符合要求。请只输出一个 JSON 对象，形如 "
    '{"overview": "200-350 字的紧凑知识概览", "knowledge_points": '
    '[{"topic": "主题短语", "core_concept": "核心概念", "details": ["论据"]}]}。'
    "要求：overview 不能为空；不要任何解释文字；不要 Markdown 代码块标记。"
)


def _repair_messages(reply: str) -> list[dict]:
    """重试时追加的纠正轮：回放上一轮回复，再明确指出错在哪。

    不带原文直接重问的话，模型收到的是完全相同的问题，大概率还是同一个毛病；
    把它的错误输出摆回去，纠正才有的放矢。
    """
    messages: list[dict] = [{"role": "assistant", "content": reply[:1000]}]
    messages.append({"role": "user", "content": _JSON_REPAIR_HINT})
    return messages


# ── 主入口 ──────────────────────────────────────────────────────────────────


def summarize_document(
    db: Session,
    *,
    task_id: str,
    filename: str,
    markdown: str,
    model_id: Optional[int] = None,
    tenant_id: Optional[int] = None,
) -> tuple[SummaryOutcome, str, str]:
    """生成知识概览与结构化知识点，返回 (结果, 概览文本, 知识点 JSON)。

    调用方（import_task_service）负责把概览写进任务行 summary 列、把知识点
    JSON 写进 key_points 列、把 to_result() 合进 result_json。本函数对「环境
    未就绪」返回 skipped（不出错），对生成失败返回 failed；都不抛异常。

    `model_id` 是导入向导里用户指定的深度思考模型；不给就用默认记录。
    `tenant_id` 决定「默认记录」按哪个组织解析 —— 不带就会落到平台级，
    组织自己配的模型反而用不上，甚至用到别家的。
    """
    if not settings.SUMMARY_ENABLED:
        return (
            SummaryOutcome(status=SUMMARY_STATUS_SKIPPED, error="服务端未开启知识概览"),
            "",
            "",
        )
    body = (markdown or "").strip()
    if not body:
        return (
            SummaryOutcome(status=SUMMARY_STATUS_SKIPPED, error="没有可概览的正文"),
            "",
            "",
        )

    from app.services.chat_model_service import resolve_chat_llm

    try:
        llm = resolve_chat_llm(db, model_id, tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001 - 模型未配置属环境未就绪，跳过而非失败
        log.info("知识概览跳过（无可用大模型）：%s task_id=%s", exc, task_id)
        return (
            SummaryOutcome(
                status=SUMMARY_STATUS_SKIPPED,
                error=f"未生成：{exc}",
            ),
            "",
            "",
        )

    max_chars = settings.SUMMARY_MAX_INPUT_CHARS
    truncated = len(body) > max_chars
    if truncated:
        body = body[:max_chars]
    base_messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"【文件名】{filename}\n\n【正文】\n{body}",
        },
    ]

    last_error: Optional[Exception] = None
    messages = base_messages
    # 概览是「照正文重组」，不需要推理：所有厂商统一按「关闭思考」发参数。
    # 但各家的参数形态完全不同（阿里云 enable_thinking、智谱/火山 thinking.type、
    # 月之暗面/百度 reasoning_effort、混元两者叠加…），差异全部记在
    # `model_catalog.THINKING_PROFILES` 里，这里只做一次翻译，不按厂商写分支。
    # 关闭不了的模型（glm-5.3 / glm-4.7 强制思考、kimi-k2.7-code 无参数、
    # 未登记的 MiniMax / 百度模型）由那张表降级成最低档或返回空，不会报错。
    from app.services import thinking_params

    extra_body = thinking_params.thinking_body(
        "off", vendor=(llm.provider or "").lower(), model=llm.model
    )
    # 少数组合会拒收这些参数：例如把 GLM-5.3 挂到阿里云兼容端点上，
    # enable_thinking=false 不被接受、直接 400。这类失败不该让整份概览作废，
    # 所以一旦调用失败就摘掉参数，用厂商默认行为把内容拿回来。
    drop_extra_body = False

    for attempt in range(settings.SUMMARY_MAX_RETRIES + 1):
        reply = ""
        try:
            reply = chat_text(
                messages,
                api_base=llm.api_base,
                api_key=llm.api_key,
                model=llm.model,
                extra_body=None if drop_extra_body else extra_body,
            )
            parsed = parse_summary_json(reply)
            # overview 是这份产物的主体，缺了等于没交作业。当成可重试的失败，
            # 让下一轮带着纠正提示再要一次，而不是默默返回一份空概览。
            if not parsed.overview:
                raise ValueError("模型没有返回 overview 字段")
        except (RuntimeError, ValueError) as exc:
            last_error = exc
            # 调用层失败（参数被拒 / 网关不认识该字段）：下一轮不再带生成参数。
            # 只是解析失败（ValueError）则保留参数，这两类失败的处置不同。
            if extra_body and not drop_extra_body and isinstance(exc, RuntimeError):
                drop_extra_body = True
                log.warning(
                    "知识概览：带思考参数调用失败，改用厂商默认参数重试 task_id=%s 参数=%s 原因=%s",
                    task_id,
                    extra_body,
                    exc,
                )
            if attempt < settings.SUMMARY_MAX_RETRIES:
                # 只有真拿到回复才追加纠正轮；纯网络错误重发原问题即可
                if reply:
                    messages = base_messages + _repair_messages(reply)
                time.sleep(1)
            continue

        log.info(
            "知识概览完成%s：%s task_id=%s 字数=%d 知识点=%d",
            "（正文超长已截断）" if truncated else "",
            filename,
            task_id,
            len(parsed.overview),
            len(parsed.knowledge_points),
        )
        key_points_json = (
            json.dumps(
                [kp.to_dict() for kp in parsed.knowledge_points], ensure_ascii=False
            )
            if parsed.knowledge_points
            else ""
        )
        return (
            SummaryOutcome(
                status=SUMMARY_STATUS_BUILT,
                summary=parsed.overview,
                model=llm.model,
            ),
            parsed.overview,
            key_points_json,
        )

    log.warning("知识概览失败：task_id=%s 原因=%s", task_id, last_error)
    return (
        SummaryOutcome(
            status=SUMMARY_STATUS_FAILED,
            error=f"{type(last_error).__name__}: {last_error}" if last_error else "未知错误",
        ),
        "",
        "",
    )
