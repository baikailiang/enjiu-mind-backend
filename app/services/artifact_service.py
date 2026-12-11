"""知识总结 / 知识图解 / 思维导图：按需生成的后置 LLM 产物。

与知识概览（导入时自动生成、写进 summary 列）不同，这三种产物**不在解析阶段生成**：
它们体积大、耗 Token 多，而且不是每个文档都需要看。改为在结果详情里由用户手动触发，
生成一次后落库缓存（存在 result_json.artifacts 下），之后直接读缓存、不再调模型。

三种产物共用一套同步 LLM 调用（`summary_service.chat_text`）与同一套重试/兜底语义，
只有 System Prompt 与输出清洗不同：
- 知识总结：结构化 Markdown（分节 + 表格），信息密度优先
- 知识图解：**原生 SVG**（固定几何模板，前端消毒后直渲染；历史存量是 Mermaid
  flowchart，清洗与前端渲染都保留双协议兼容）
- 思维导图：Markdown 层次大纲（前端用 Markmap 渲染，不走 Mermaid）

图解产物的清洗是重点：模型很容易带上 ```svg 围栏、或者在正文前后写一句「以下是…」，
闭合标签之后还会继续唠叨。清洗要把这些剥干净，只留 <svg>…</svg> 本体，
否则前端的流式抽取会抽进废话。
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

【结构】按下面的骨架写，材料没有的环节就跳过，不要硬凑。
**每一级都要带 Markdown 标记**——纯文字分行会渲染成和正文一样的段落，看不出层级：
1. 首行用**一级标题**：`# 知识总结：<这份材料到底讲了什么>`，标题正文 20-40 字，
   是结论不是标题复述。
2. 分节用**二级标题**：`## 一、<4-8 字的小标题>`（如 `## 一、漏洞基本信息`、
   `## 二、身份认证绕过`）。序号用中文数字，后面跟顿号。
   每节下用无序列表（`- `）列 2-5 条要点，**每条要点必须带具体事实**：数字、版本号、
   接口路径、参数名、文件名、时间点、专有名词。禁止「介绍了相关方法」这种没有信息量的条目。
3. 涉及并列对比（多种类型 / 多个方案 / 多个后果）时，用 Markdown 表格呈现，列名写清楚。
4. 结尾用**引用块**给一句提示：`> **提示：** <最值得注意的一点或最该采取的行动>`。

**标题必须带 `#` / `##` 前缀**，这是硬要求：不带符号的标题在页面上和正文长得一样，
用户分不出层级。

【硬要求】
- 每个分句都要带新信息。禁止「非常重要」「值得关注」「内容丰富」这类评价。
- 数字、路径、参数只能来自正文，绝不编造。正文没有就换成具体功能名、场景名。
- 不要复述原文段落，要重新组织成「结论先行」的清单。
- 篇幅 800-1500 字。宁可短而实，不要长而空。"""

_DIAGRAM_PROMPT = """你是顶级企业知识库（对标腾讯乐享 / Work Buddy）的内容策展专家。阅读给定正文，产出一张 **原生 SVG 知识图解**。

只输出一个 ```svg 代码块，块内是完整 SVG 源码。**块外不要写任何文字。**

【图的内容】把正文里的**要素与关系**画出来：
- 第一层是主题（1 个卡片），第二层是分类（2-4 个卡片），第三层是具体项（每个分类下 1-3 个卡片）。
- 卡片文案是 4-12 字的中文短语，不写整句。分类卡片带一行 8-20 字的副标题。
- 6-14 个卡片为宜。内容太多就合并同类项，图不是清单。

【几何布局】（坐标全部查表，禁止自创数值之外的偏移）
- 画布：viewBox="0 0 760 H"，根元素写 width="100%"；H = 232 + 该分类下最多卡片数 × 76 + 24。
- 卡片尺寸固定：主题卡 320×56（x=220，y=16）；分类卡与项卡 220×64。
- 卡片列位置（横向最多 3 列）：第 1 列 x=20，第 2 列 x=270，第 3 列 x=520。
- **文字 x 直接查这张表，不要做任何加减**：主题卡内文字 x=380；第 1 列卡片内文字 x=130；
  第 2 列 x=380；第 3 列 x=630。所有层（分类卡、项卡）都一样。
- 分类卡 y=132；项卡从 y=232 开始纵向排，同一列相邻卡片 y 相差 76。
  分类卡文字 y 用 154（主）/176（副）；项卡文字 y 用「卡片 y+32」。
- 连线用 <path> 竖线（V）与横线（H），主题底边中点(380,72)→分类卡顶边中点，
  分类卡底边中点→它下面每个项卡顶边中点，都带 marker-end="url(#dg-arrow)"。

【写法硬要求】（违反任何一条都会导致渲染失败或流式卡顿）
- **一行只写一个元素**（一个 <rect>、一条 <path>、一个 <text> 各占一行）。这是硬要求：
  前端是边生成边画的，一行一个元素才能每收到一行就多画一点。
- 所有颜色**只能用 var(--dg-…)** 设计令牌（见下方模板的 <style>），不要写死十六进制色，
  写死颜色在暗色主题下会刺眼甚至看不清。
- <text> 一律带 class（.dg-t 主文字 / .dg-s 副文字）与 text-anchor="middle"、
  dominant-baseline="central"，x 取所在卡片的水平中心。
- 文字不要换行（<tspan> 只在必须两行时用，dy 递进 18）。
- 不要写 <script>、onclick、foreignObject、外部 href、图片引用——前端会直接删掉这些。
- 中文正常写在 <text> 里，不要用 HTML 实体。

【模板】严格按下面的骨架写（只改 viewBox 的高度 H、卡片坐标查表、文字内容；
<style>、<defs> 两段原样保留）：

```svg
<svg width="100%" viewBox="0 0 760 360" role="img" xmlns="http://www.w3.org/2000/svg">
<title>主题：一句话概括这张图</title>
<desc>分层说明：第一层主题，第二层分类，第三层具体项</desc>
<style>
.dg-t{font-size:14px;font-weight:600;fill:var(--dg-text)}
.dg-s{font-size:12px;font-weight:400;fill:var(--dg-sub)}
.dg-card{fill:var(--dg-card);stroke:var(--dg-border);stroke-width:1}
.dg-line{stroke:var(--dg-line);stroke-width:1.5;fill:none}
</style>
<defs>
<marker id="dg-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
<path d="M2 1L8 5L2 9" fill="none" stroke="var(--dg-line)" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
</marker>
</defs>
<rect class="dg-card" x="220" y="16" width="320" height="56" rx="12"/>
<text class="dg-t" x="380" y="44" text-anchor="middle" dominant-baseline="central">主题短语</text>
<path class="dg-line" d="M380 72 V112" marker-end="url(#dg-arrow)"/>
<rect class="dg-card" x="20" y="132" width="220" height="64" rx="10"/>
<text class="dg-t" x="130" y="154" text-anchor="middle" dominant-baseline="central">分类一</text>
<text class="dg-s" x="130" y="176" text-anchor="middle" dominant-baseline="central">分类一的副标题</text>
<path class="dg-line" d="M130 196 V216" marker-end="url(#dg-arrow)"/>
<rect class="dg-card" x="20" y="232" width="220" height="64" rx="10"/>
<text class="dg-t" x="130" y="254" text-anchor="middle" dominant-baseline="central">具体项一</text>
<text class="dg-s" x="130" y="276" text-anchor="middle" dominant-baseline="central">具体项的补充说明</text>
</svg>
```

整体用 ```svg 开头、``` 结尾包裹（这是前后端约定的分流协议）。"""

_MINDMAP_PROMPT = """你是顶级企业知识库（对标腾讯乐享 / Work Buddy）的内容策展专家。阅读给定正文，产出一份**思维导图大纲**。

用 `<mindmap>` 与 `</mindmap>` 把 Markdown 层次大纲包起来，**标签之外不要写任何文字**。

【大纲写法】
- 用 Markdown 的层级标题与列表：`#` 是中心主题，`##` 是一级分支，`-` 是下级节点。
- 一级分支 3-6 个，是并列的主要板块；每个分支下 2-5 个节点，最多下钻到第 4 层。
- 节点是名词短语（4-12 字），不是句子；同一层级的节点要互斥、不重叠。

【硬要求】
- **必须用 `<mindmap>` 包裹**，标签外一个字都不要有。
- **一行一个节点**，靠缩进表达层级（每层 2 个空格）。这是硬要求：前端是
  边生成边画的，一行一个节点才能每收到一行就多画一点。
- 节点文字里不要出现括号、方括号；`#` 只出现在行首表示层级。
- 不要输出 Markdown 代码块标记（不要 ```）。

【示例】
<mindmap>
# 黄河水利职业技术学院安全漏洞报告
## 漏洞基本信息
- 资产为第二课堂系统
- 互联网可访问
## 身份认证绕过
- 漏洞点 手机号或学号加姓名
- 影响 批量获取学生信息
## 文件上传漏洞
- 上传点 后台通知功能
- 影响 存储型 XSS
</mindmap>"""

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


def _extract_fenced(text: str, lang: str) -> str:
    """取出 ```<lang> … ``` 之间的内容。

    结尾的 ``` 可能还没到（流式截断 / 模型忘写），所以闭合标记是可选的。
    整段里找不到开头的围栏就原样返回 —— 模型没按协议写时至少别把内容丢了。
    """
    match = re.search(rf"```{lang}\s*\n(.*?)(?:\n```|$)", text, re.DOTALL)
    return match.group(1).strip() if match else text.strip()


def _extract_tagged(text: str, tag: str) -> str:
    """取出 <tag> … </tag> 之间的内容；闭合标签可选（流式中途必然还没到）。"""
    match = re.search(rf"<{tag}>\s*(.*?)\s*(?:</{tag}>|$)", text, re.DOTALL)
    return match.group(1).strip() if match else text.strip()


def _clean_diagram(text: str) -> str:
    """知识图解：新协议取 ```svg 块（LLM 直出 SVG），历史/降级协议取 ```mermaid 块。

    SVG 分支：剥围栏后截到 </svg>（模型偶尔在闭合标签之后还会唠叨几句），
    并确保首行是 <svg 开头 —— 前面混进来的解释文字一并丢掉。
    Mermaid 分支保留原有行为（剥围栏、丢废话、补指令头）。
    """
    if "<svg" in text:
        body = _extract_fenced(text, "svg")
        # 围栏里的正文若又自带一层 <svg>…，直接用标签截取兜一遍
        svg_start = body.find("<svg")
        if svg_start > 0:
            body = body[svg_start:]
        svg_end = body.rfind("</svg>")
        if svg_end != -1:
            body = body[: svg_end + len("</svg>")]
        if len(body) > MAX_ARTIFACT_CHARS:
            body = body[:MAX_ARTIFACT_CHARS].rstrip()
        return body.strip()

    body = _strip_fence(_extract_fenced(text, "mermaid"))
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
    """思维导图：按协议取出 `<mindmap>` 里的 Markdown 大纲。

    这里**不含任何 Mermaid 处理** —— 思维导图改用 Markmap 渲染（D3 架构），
    输入是 Markdown 层级列表，天然支持贝塞尔曲线、多分支染色与折叠缩放，
    而且流式遇到残缺行时容错极高（列表语法是行级的）。

    清洗只做两件事：剥掉协议标签、把 Tab 换成空格（列表靠缩进表达层级，
    混用 Tab 会让层级错乱）。
    """
    body = _extract_tagged(text, "mindmap")
    body = body.replace("\t", "  ")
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
# 思考深度 → 厂商参数的映射已迁到 `thinking_params.py`（数据在
# `model_catalog.THINKING_PROFILES`）—— 这里只管产物生成。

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


def resolve_llm(
    db: Session, model_id: Optional[int] = None, *, tenant_id: Optional[int] = None
) -> Any:
    """解析作答模型；模型中心没配就抛异常，由调用方转成 skipped。

    给了 model_id 就用模型中心里那一条「深度思考」记录（用户在弹窗里选的），
    否则沿用默认记录 —— 与 RAG 问答同源，不另起一套选择规则。

    `tenant_id` 决定归属：显式指定的那条同样要过归属校验，否则传一个别组织的
    id 就能用对方的接口地址与密钥生成产物。
    """
    if model_id is None:
        from app.services.rag_chat_service import resolve_chat_llm

        return resolve_chat_llm(db, tenant_id=tenant_id)

    from app.core.workflow_engine.executors.llm import LlmConfig
    from app.models.ai_model import MODEL_TYPE_LLM, AiModel
    from app.services import ai_model_service, vlm_client

    record = db.get(AiModel, int(model_id))
    if record is None or record.model_type != MODEL_TYPE_LLM:
        raise RuntimeError(f"找不到这条深度思考模型：id={model_id}")
    if not ai_model_service.usable_by(record, tenant_id):
        raise RuntimeError(f"找不到这条深度思考模型：id={model_id}")
    if not record.enabled:
        raise RuntimeError(f"模型「{record.name}」已停用，请到「学校管理端 → 模型」启用或换一个")
    if not ai_model_service.is_model_usable(db, record, tenant_id):
        raise RuntimeError(
            f"模型「{record.name}」尚未授权给本组织，请联系平台管理员"
        )
    if str(getattr(record, "deploy_type", "")) == "local":
        return LlmConfig(
            provider="custom",
            model=record.model_name,
            api_base=record.api_base,
            api_key=record.api_key,
        )
    vendor = vlm_client.resolve_vendor(
        record.vendor, model=record.model_name, record=record
    )
    if not vendor.is_ready:
        missing = "、".join(vlm_client.missing_settings(vendor))
        raise RuntimeError(
            f"登记的「{record.name}」不完整（缺 {missing}），请先到「学校管理端 → 模型」补全"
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
    tenant_id: Optional[int] = None,
) -> ArtifactOutcome:
    """按需生成一种产物。语义与知识概览一致：环境未就绪返回 skipped，
    生成失败返回 failed，都不抛异常。调用方负责缓存判定与落库。

    `tenant_id` 决定用哪个组织登记的大模型 —— 同一套模型解析在这里也必须
    带租户，否则甲组织的文档会被乙组织登记的模型（以及密钥）处理。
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
        llm = resolve_chat_llm(db, tenant_id=tenant_id)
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
