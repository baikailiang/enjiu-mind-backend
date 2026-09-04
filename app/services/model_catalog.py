"""
模型厂商目录：选完厂商后自动带出接口地址与可选模型。

这里是**唯一的一份**厂商清单，前端的下拉框、自动填充的 URL、模型名候选全部从
`GET /models/vendors` 拿，不在前端再抄一份。

地址与厂商标识沿用项目里已经在用的那套（`vlm_client.VENDORS`）：视觉模型的地址
和大语言模型是同一个 base（都是各家的 OpenAI 兼容端点），向量模型多数厂商也走
同一个 base，只有模型名不同，所以按「用途 -> 厂商 -> 推荐模型」三层组织。
"""
from dataclasses import dataclass

from app.models.ai_model import (
    MODEL_TYPE_EMBEDDING,
    MODEL_TYPE_LLM,
    MODEL_TYPE_VLM,
)
from app.services import vlm_client


# 向量模型吃什么内容。这一类里「只吃文本」和「文本之外还能直接吃图片」是两种模型，
# 建出来的集合互不通用，所以要在候选和已登记的卡片上标出来，别让人选错。
# 只对 embedding 有意义，另两类不下发这个字段。
MODALITY_TEXT = "text"
MODALITY_MULTIMODAL = "multimodal"


@dataclass(frozen=True)
class ModelChoice:
    """一个推荐模型：值是调接口时要传的模型名，标签给人看。"""

    value: str
    label: str
    # 向量模型才有：该模型的输出维度，建集合时要与它对齐
    dimension: int = 0
    # 向量模型才有：这个模型吃什么内容，见 MODALITY_*
    modality: str = MODALITY_TEXT


# 各厂商在三类用途下的推荐模型。
#
# 键的有无表示「这家支不支持这一类」：不写这个键就不会出现在该用途的厂商列表里
# （DeepSeek 没有 embedding 接口，就别让它出现在向量模型里）。写了但给空数组，
# 表示「支持，但模型名要用户自己填」——豆包的模型名是控制台里建的推理接入点 ID，
# 硅基流动的是「组织/模型名」的完整串且随上架变动，都属于这种情况。
#
# 向量模型这一类还有个硬约束：弹窗里没有维度输入框，维度只能来自这里选中的模型，
# 所以要支持 embedding 就必须至少给一个带 dimension 的候选，否则建不出来。
VENDOR_MODELS: dict[str, dict[str, list[ModelChoice]]] = {
    "qwen": {
        MODEL_TYPE_LLM: [
            ModelChoice("qwen-plus", "qwen-plus（均衡）"),
            ModelChoice("qwen-max", "qwen-max（效果最好）"),
            ModelChoice("qwen-turbo", "qwen-turbo（最快）"),
        ],
        MODEL_TYPE_VLM: [
            ModelChoice("qwen-vl-max-latest", "qwen-vl-max-latest（推荐）"),
            ModelChoice("qwen-vl-plus", "qwen-vl-plus"),
        ],
        MODEL_TYPE_EMBEDDING: [
            ModelChoice("text-embedding-v3", "text-embedding-v3", 1024),
            ModelChoice("text-embedding-v2", "text-embedding-v2", 1536),
        ],
    },
    "zhipu": {
        MODEL_TYPE_LLM: [
            ModelChoice("glm-4-plus", "glm-4-plus（推荐）"),
            ModelChoice("glm-4-air", "glm-4-air（性价比）"),
        ],
        MODEL_TYPE_VLM: [
            ModelChoice("glm-4v-plus", "glm-4v-plus（推荐）"),
            ModelChoice("glm-4v", "glm-4v"),
        ],
        MODEL_TYPE_EMBEDDING: [
            ModelChoice("embedding-3", "embedding-3", 2048),
        ],
    },
    "doubao": {
        # 豆包三类都要填控制台里的推理接入点 ID，没有通用模型名
        MODEL_TYPE_LLM: [],
        MODEL_TYPE_VLM: [],
        MODEL_TYPE_EMBEDDING: [],
    },
    "openai": {
        MODEL_TYPE_LLM: [
            ModelChoice("gpt-4o-mini", "gpt-4o-mini（性价比）"),
            ModelChoice("gpt-4o", "gpt-4o"),
        ],
        MODEL_TYPE_VLM: [
            ModelChoice("gpt-4o", "gpt-4o（推荐）"),
            ModelChoice("gpt-4o-mini", "gpt-4o-mini"),
        ],
        MODEL_TYPE_EMBEDDING: [
            ModelChoice("text-embedding-3-large", "text-embedding-3-large", 3072),
            ModelChoice("text-embedding-3-small", "text-embedding-3-small", 1536),
        ],
    },
    "deepseek": {
        MODEL_TYPE_LLM: [
            ModelChoice("deepseek-v4-flash", "deepseek-v4-flash（快、便宜）"),
            ModelChoice("deepseek-v4-pro", "deepseek-v4-pro（效果最好）"),
        ],
        MODEL_TYPE_VLM: [
            ModelChoice(
                "deepseek-v4-flash-vision-exp", "deepseek-v4-flash-vision-exp（实验版）"
            ),
        ],
        # 官方没有 embedding 接口，不写 MODEL_TYPE_EMBEDDING
    },
    "moonshot": {
        # k3 一个模型同时吃文字和图片，两类都指向它
        MODEL_TYPE_LLM: [ModelChoice("kimi-k3", "kimi-k3（旗舰，1M 上下文）")],
        MODEL_TYPE_VLM: [ModelChoice("kimi-k3", "kimi-k3（同一个模型，支持图片输入）")],
    },
    "hunyuan": {
        MODEL_TYPE_LLM: [
            ModelChoice("hunyuan-turbos-latest", "hunyuan-turbos-latest（推荐）"),
            ModelChoice("hunyuan-lite", "hunyuan-lite（免费额度大）"),
        ],
        MODEL_TYPE_VLM: [ModelChoice("hunyuan-vision", "hunyuan-vision")],
        MODEL_TYPE_EMBEDDING: [
            ModelChoice("hunyuan-embedding", "hunyuan-embedding", 1024),
        ],
    },
    "siliconflow": {
        # 聚合平台，对话与视觉的模型 ID 随上架频繁变动，不预置候选
        MODEL_TYPE_LLM: [],
        MODEL_TYPE_VLM: [],
        MODEL_TYPE_EMBEDDING: [
            ModelChoice("BAAI/bge-m3", "BAAI/bge-m3（多语言，与本地默认同款）", 1024),
            ModelChoice("Pro/BAAI/bge-m3", "Pro/BAAI/bge-m3（付费版，同维度）", 1024),
        ],
    },
    "minimax": {
        MODEL_TYPE_LLM: [ModelChoice("MiniMax-M3", "MiniMax-M3（推荐）")],
    },
}

# 需要用户自己填模型名的厂商，给一句能照着做的提示（当输入框的 placeholder 用）
VENDOR_MODEL_HINTS: dict[str, str] = {
    "doubao": "填控制台里「推理接入点」的 ID，形如 ep-20260101-abcde",
    "siliconflow": "从模型广场复制完整 ID，形如 deepseek-ai/DeepSeek-V3",
}

# 本地部署的向量模型：走 OpenAI 兼容的 /embeddings 接口，
# Xinference / TEI / vLLM / one-api 都认这套协议。
# 只放 bge-m3 一个——本地这条路径就按「零配置」设计，多给候选反而要用户做选择；
# 和 settings 里的 EMBEDDING_MODEL / EMBEDDING_DIM 默认值保持一致
LOCAL_EMBEDDING_MODELS = [
    ModelChoice("bge-m3", "bge-m3（推荐，多语言）", 1024),
]

# 本地部署时的地址示例，填进输入框当占位符
LOCAL_API_BASE_PLACEHOLDER = "http://127.0.0.1:9997/v1"


def _choice_payload(choice: ModelChoice, *, with_modality: bool = False) -> dict:
    payload = {"value": choice.value, "label": choice.label}
    if choice.dimension:
        payload["dimension"] = choice.dimension
    if with_modality:
        # 只有向量模型分「文本 / 多模态」，另两类带上这个字段只会误导
        payload["modality"] = choice.modality
    return payload


def vendors_for(model_type: str) -> list[dict]:
    """列出某个用途下可选的云厂商，带接口地址与推荐模型。

    只列在 VENDOR_MODELS 里声明了这一类的厂商，键的含义见 VENDOR_MODELS 上方说明。
    """
    with_modality = model_type == MODEL_TYPE_EMBEDDING
    result: list[dict] = []
    for key, vendor in vlm_client.VENDORS.items():
        per_type = VENDOR_MODELS.get(key, {})
        if model_type not in per_type:
            continue
        choices = per_type[model_type]
        result.append(
            {
                "value": key,
                "label": vendor.label,
                # 选完厂商前端直接把这个填进「接口地址」输入框
                "api_base": vendor.api_base,
                "models": [
                    _choice_payload(c, with_modality=with_modality) for c in choices
                ],
                "model_hint": VENDOR_MODEL_HINTS.get(key, ""),
            }
        )
    return result


def catalog() -> dict:
    """整份目录：三类用途各自可选的厂商、模型，以及本地部署的候选。"""
    return {
        "model_types": [
            {
                "value": MODEL_TYPE_EMBEDDING,
                "label": "向量模型",
                # 不写成「把文本转成向量」：多模态向量模型也吃图片，
                # 说窄了用户会以为图文检索得另配一套
                "description": "把文本、图片、视频等内容转成向量",
                # 只有向量模型允许本地部署
                "allow_local": True,
                "vendors": vendors_for(MODEL_TYPE_EMBEDDING),
                "local_models": [
                    _choice_payload(c, with_modality=True)
                    for c in LOCAL_EMBEDDING_MODELS
                ],
                "local_api_base_placeholder": LOCAL_API_BASE_PLACEHOLDER,
            },
            {
                "value": MODEL_TYPE_LLM,
                "label": "大语言模型",
                # 别写成「检索问答（RAG）作答用」：模型是整个平台在用的，
                # 只提 RAG 会让人以为不配知识库就用不上
                "description": "智能体与问答核心",
                "allow_local": False,
                "vendors": vendors_for(MODEL_TYPE_LLM),
                "local_models": [],
                "local_api_base_placeholder": "",
            },
            {
                "value": MODEL_TYPE_VLM,
                "label": "视觉模型",
                "description": "看懂画面、文档配图与图表理解",
                "allow_local": False,
                "vendors": vendors_for(MODEL_TYPE_VLM),
                "local_models": [],
                "local_api_base_placeholder": "",
            },
        ]
    }
