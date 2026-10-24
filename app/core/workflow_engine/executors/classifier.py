"""
问题分类器（Question Classifier）：LLM 意图分类 + 命名分支路由。

配置：
{
    "query": "{{#start_1.query#}}",
    "classes": [{"id": "order", "name": "查订单", "description": "..."}],
    "provider": "qwen", "model": "...", "model_type": "llm",
    "api_key": "", "api_base": "",
    "temperature": 0.0
}

模型选择与 LLM 节点同一套链路：带 model_type 时优先按「用途+厂商+模型名」
去模型中心解析凭据，再回落环境变量 / 手填密钥 —— 只在模型中心配了密钥的
部署里分类器也能直接跑。

分支机制与条件分支一致：命中类别的出边 sourceHandle = "case-<id>"；
模型输出对不上任何类别、或明确回答「无法判断」时走 "else" 分支
（未接 else 线则下游自然跳过），不再让整次运行失败。
输出：{category, category_id}（未命中时两者为空串）
"""
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)
from app.core.workflow_engine.executors.llm import chat_completion, resolve_llm_config

# 允许模型在「都不匹配」时明确弃权。为什么必须有这个出口：原提示词只说「选最匹配的一个」，
# 模型只能硬挑 —— 真机验证过「你好，在吗」被分到「查订单」（18 秒、820 tokens 白烧），
# 而 else 分支永远走不到，形同虚设。
_SYSTEM = (
    "你是一个意图分类器。根据用户输入，从给定类别中选择最匹配的一个，只输出该类别的名称。"
    "如果所有类别都不匹配（例如打招呼、寒暄、与业务无关的问题），只输出「无法判断」。"
    "不要输出任何其他内容。"
)

# 模型「弃权」时会输出的词。命中这些词一律按未命中处理（走 else），
# 不再交给下面的「包含匹配」——否则类别名里带「判断」二字时会被误命中。
_NO_MATCH_MARKERS = {"无法判断", "无法分类", "none", "unknown", "n/a"}

# 模型经常带标点/引号输出（「无法判断。」「“none”」），比对弃权词前先剥掉这些装饰，
# 否则「无法判断。」会被下面的包含匹配误命中名字叫「判断」的类别（自测抓到的坑）。
_DECORATIONS = " \t\n\r。．.!！?？,，;；:：\"'“”‘’「」『』（）()[]【】<>《》"


class QuestionClassifierExecutor(NodeExecutor):
    node_type = "question_classifier"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        classes = ctx.get("classes") or []
        classes = [c for c in classes if isinstance(c, dict) and c.get("id") and c.get("name")]
        if not classes:
            raise ClassifiedError(
                ErrorCode.CLASSIFICATION_PARSE_FAILED,
                f"分类节点 {ctx.node.id} 未配置任何分类类别",
                suggestion="至少添加一个分类（名称 + 描述），每个分类会生成独立的下游分支连线。",
            )
        query = str(ctx.resolve(ctx.get("query") or "")).strip()
        if not query:
            raise ClassifiedError(
                ErrorCode.CLASSIFICATION_PARSE_FAILED,
                f"分类节点 {ctx.node.id} 的分类输入为空",
                suggestion="检查 query 引用的上游变量是否存在（上游分支可能被跳过，可用变量聚合兜底）。",
            )

        class_lines = "\n".join(
            f"- {c['name']}" + (f"（{c['description']}）" if c.get("description") else "") for c in classes
        )
        user_prompt = (
            f"可选类别：\n{class_lines}\n\n用户输入：{query}\n\n"
            "输出类别名称（都不匹配则输出「无法判断」）："
        )

        cfg = resolve_llm_config(
            provider=str(ctx.get("provider") or "custom"),
            model=str(ctx.get("model") or ""),
            api_base=str(ctx.get("api_base") or ""),
            api_key=str(ctx.get("api_key") or ""),
            model_type=str(ctx.get("model_type") or ""),
            node_id=ctx.node.id,
            tenant_id=ctx.tenant_id,
        )
        try:
            temperature = float(ctx.get("temperature") or 0.0)
        except (TypeError, ValueError):
            temperature = 0.0

        text, usage, _ = await chat_completion(
            cfg,
            [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user_prompt}],
            temperature=max(0.0, min(temperature, 2.0)),
            max_tokens=int(ctx.get("max_tokens") or 32),
            timeout=_clamp(ctx.get("timeout"), 60.0),
            stream=False,
        )

        matched = _match_category(text, classes)
        if matched is None:
            # 未命中不是错误：走 else 分支。没接 else 线时下游按「分支未命中」
            # 自然跳过，整次运行仍然成功 —— 与前端 else 手柄、if_else 的语义对齐
            ctx.emit_log(
                "warn",
                f"模型输出「{text.strip()[:40]}」未命中任何分类，已走 else 分支",
            )
            return NodeExecutionResult(
                outputs={"category": "", "category_id": ""},
                metadata={
                    "branch": "else",
                    "inputs": {"query": query, "classes": [c["name"] for c in classes]},
                    "raw_output": text.strip()[:200],
                    "model": cfg.model,
                },
                usage=usage,
            )

        branch = f"case-{matched['id']}"
        ctx.emit_log("info", f"分类命中：{matched['name']}（{text.strip()[:40]}）")
        return NodeExecutionResult(
            outputs={"category": matched["name"], "category_id": matched["id"]},
            metadata={
                "branch": branch,
                "inputs": {"query": query, "classes": [c["name"] for c in classes]},
                "raw_output": text.strip()[:200],
                "model": cfg.model,
            },
            usage=usage,
        )

    def branch_taken(self, node, result) -> str | None:
        return result.metadata.get("branch")


def _match_category(text: str, classes: list[dict]) -> dict | None:
    normalized = text.strip().lower()
    if not normalized:
        return None
    # 1. 精确匹配名称或 id（真有类别就叫「无法判断」时，仍按类别走）
    for c in classes:
        if normalized == str(c["name"]).strip().lower() or normalized == str(c["id"]).strip().lower():
            return c
    # 2. 模型明确弃权 → 未命中（放在包含匹配之前，避免「无法判断」被类别名里的
    #    「判断」二字误命中）。先剥掉标点/引号再比：模型很爱输出「无法判断。」
    if normalized.strip(_DECORATIONS) in _NO_MATCH_MARKERS:
        return None
    # 3. 包含匹配（模型输出可能带修饰）
    for c in classes:
        name = str(c["name"]).strip().lower()
        if name and (name in normalized or normalized in name):
            return c
    return None


def _clamp(raw, default: float) -> float:
    try:
        return max(1.0, min(float(raw), 600.0))
    except (TypeError, ValueError):
        return default
