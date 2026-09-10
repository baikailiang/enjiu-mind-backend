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
class ApiBaseVar:
    """接口地址里要用户自己填的那一段（如百炼的工作空间 ID）。

    地址模板里以 `{name}` 出现，前端给一个输入框，填完再拼成最终地址提交。
    """

    # 模板里的占位符名，须与 VENDOR_TYPE_API_BASE 里 {} 中的字符串一致
    name: str
    # 表单上的标签
    label: str
    # 填写说明，当输入框的 placeholder 用
    hint: str
    # 去哪儿能查到这个值
    doc_url: str = ""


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
            ModelChoice("qwen3.8-max", "qwen3.8-max（效果最好）"),
            ModelChoice("qwen3.8-flash", "qwen3.8-flash（最快）"),
            ModelChoice("qwen3.7-plus", "qwen3.7-plus（均衡）"),
        ],
        MODEL_TYPE_VLM: [
            ModelChoice("qwen3.8-max", "qwen3.8-max（效果最好）"),
            ModelChoice("qwen3.8-flash", "qwen3.8-flash（最快）"),
            ModelChoice("qwen3-vl-plus", "qwen3-vl-plus（视觉专用）"),
        ],
        MODEL_TYPE_EMBEDDING: [
            ModelChoice("qwen3.7-text-embedding", "qwen3.7-text-embedding（效果最好）", 1024),
            ModelChoice(
                "qwen3.7-text-embedding-flash",
                "qwen3.7-text-embedding-flash（快、便宜）",
                1024,
            ),
        ],
    },
    "zhipu": {
        MODEL_TYPE_LLM: [
            ModelChoice("glm-5.3", "glm-5.3（效果最好）"),
            ModelChoice("glm-5.2", "glm-5.2"),
            ModelChoice("glm-5", "glm-5"),
            ModelChoice("glm-4.7", "glm-4.7（性价比）"),
        ],
        MODEL_TYPE_VLM: [
            ModelChoice("glm-4.6v", "glm-4.6v（效果最好）"),
            ModelChoice("glm-5v-turbo", "glm-5v-turbo"),
            ModelChoice("glm-4.6v-flash", "glm-4.6v-flash（快、便宜）"),
        ],
        MODEL_TYPE_EMBEDDING: [
            ModelChoice("embedding-3", "embedding-3", 2048),
        ],
    },
    "doubao": {
        # 深度思考与视觉这两类现在给出通用模型名（seed 系列一个模型同时吃文字和
        # 图片，两类指向同一批）；向量仍要填控制台里的推理接入点 ID
        MODEL_TYPE_LLM: [
            ModelChoice("doubao-seed-evolving", "doubao-seed-evolving（旗舰）"),
            ModelChoice("doubao-seed-2-1-turbo", "doubao-seed-2-1-turbo（最快）"),
            ModelChoice("doubao-seed-2-1-pro", "doubao-seed-2-1-pro（效果好）"),
        ],
        MODEL_TYPE_VLM: [
            ModelChoice("doubao-seed-evolving", "doubao-seed-evolving（旗舰）"),
            ModelChoice("doubao-seed-2-1-pro", "doubao-seed-2-1-pro（效果好）"),
            ModelChoice("doubao-seed-2-1-turbo", "doubao-seed-2-1-turbo（最快）"),
        ],
        MODEL_TYPE_EMBEDDING: [],
    },
    "openai": {
        # 深度思考、视觉理解两类里都不再列 OpenAI，所以这两个键都不写。
        # 向量那一类没提，键保留——不过前端另有一层把它从向量里也摘了
        # （见 model-catalog-supplement.ts 的 VENDOR_REMOVALS）
        MODEL_TYPE_EMBEDDING: [
            ModelChoice("text-embedding-3-large", "text-embedding-3-large", 3072),
            ModelChoice("text-embedding-3-small", "text-embedding-3-small", 1536),
        ],
    },
    "deepseek": {
        MODEL_TYPE_LLM: [
            ModelChoice("deepseek-v4-flash", "deepseek-v4-flash（快、便宜）"),
            ModelChoice("deepseek-v4-pro", "deepseek-v4-pro（效果最好）"),
            ModelChoice(
                "deepseek-v4-flash-vision-exp",
                "deepseek-v4-flash-vision-exp（实验版，支持图片输入）",
            ),
        ],
        MODEL_TYPE_VLM: [
            ModelChoice(
                "deepseek-v4-flash-vision-exp", "deepseek-v4-flash-vision-exp（实验版）"
            ),
        ],
        # 官方没有 embedding 接口，不写 MODEL_TYPE_EMBEDDING
    },
    "moonshot": {
        MODEL_TYPE_LLM: [
            ModelChoice("kimi-k3", "kimi-k3（旗舰，1M 上下文）"),
            ModelChoice("kimi-k2.6", "kimi-k2.6"),
            ModelChoice("kimi-k2.7-code", "kimi-k2.7-code（代码强化）"),
        ],
        # k 系列一个模型同时吃文字和图片，视觉这一类指向同一批
        MODEL_TYPE_VLM: [
            ModelChoice("kimi-k3", "kimi-k3（旗舰，1M 上下文）"),
            ModelChoice("kimi-k2.6", "kimi-k2.6"),
        ],
    },
    "hunyuan": {
        MODEL_TYPE_LLM: [
            ModelChoice("hy4-preview", "hy4-preview（预览版）"),
            ModelChoice("hy3", "hy3（稳定版）"),
        ],
        MODEL_TYPE_VLM: [
            ModelChoice("hy-vision-2.0-instruct", "hy-vision-2.0-instruct（推荐）"),
            ModelChoice("hunyuan-t1-vision", "hunyuan-t1-vision（深度推理）"),
            ModelChoice(
                "hunyuan-turbos-vision-video",
                "hunyuan-turbos-vision-video（支持视频）",
            ),
        ],
        MODEL_TYPE_EMBEDDING: [
            ModelChoice("hunyuan-embedding", "hunyuan-embedding", 1024),
        ],
    },
    "siliconflow": {
        # 聚合平台，模型 ID 是「组织/模型名」的完整串。深度思考与视觉两类都给出
        # 候选；ID 随上架变动，对不上时用下拉里的「手动填写」自己从模型广场复制
        MODEL_TYPE_LLM: [
            ModelChoice(
                "deepseek-ai/DeepSeek-V4-Flash", "deepseek-ai/DeepSeek-V4-Flash（快）"
            ),
            ModelChoice(
                "deepseek-ai/DeepSeek-V4-Pro", "deepseek-ai/DeepSeek-V4-Pro（效果好）"
            ),
        ],
        MODEL_TYPE_VLM: [
            ModelChoice("Qwen/Qwen3.6-35B-A3B", "Qwen/Qwen3.6-35B-A3B"),
        ],
        MODEL_TYPE_EMBEDDING: [
            ModelChoice("BAAI/bge-m3", "BAAI/bge-m3（多语言，与本地默认同款）", 1024),
            ModelChoice("Pro/BAAI/bge-m3", "Pro/BAAI/bge-m3（付费版，同维度）", 1024),
        ],
    },
    "minimax": {
        MODEL_TYPE_LLM: [
            ModelChoice("MiniMax-M3", "MiniMax-M3（推荐）"),
            ModelChoice("MiniMax-M2.7", "MiniMax-M2.7"),
            ModelChoice(
                "MiniMax-M2.7-highspeed", "MiniMax-M2.7-highspeed（低延迟）"
            ),
        ],
    },
    # 10. 新增百度千帆。只声明了 MODEL_TYPE_LLM，所以只出现在深度思考那一类里
    "baidu": {
        MODEL_TYPE_LLM: [
            ModelChoice("ernie-5.1", "ernie-5.1（效果最好）"),
            ModelChoice("ernie-5.0", "ernie-5.0"),
            ModelChoice("ernie-4.5-turbo", "ernie-4.5-turbo（快、便宜）"),
        ],
    },
}

# 需要用户自己填模型名的厂商，给一句能照着做的提示（当输入框的 placeholder 用）。
# 这两家现在只在视觉 / 向量那几类上还要自己填（深度思考已给出候选），提示语按那些
# 类的口径写；前端只在「手动填写」那一支才用它当 placeholder，给了候选也不冲突
VENDOR_MODEL_HINTS: dict[str, str] = {
    "doubao": "填控制台里「推理接入点」的 ID，形如 ep-20260101-abcde",
    "siliconflow": "从模型广场复制完整 ID，形如 deepseek-ai/DeepSeek-V4-Pro",
}

# 「厂商 × 用途」维度上覆盖接口地址。
#
# vlm_client.VENDORS 里那个 api_base 是厂商级的、三类用途共用；但有的厂商在某一类
# 上换了域名——千问的向量模型走百炼的工作空间专属地址，和对话/视觉的 dashscope
# 公共地址不是一回事。这种情况只覆盖那一类，别动厂商级的值。
#
# 地址里可以带 `{占位符}`，占位符声明在 VENDOR_API_BASE_VARS 里，由用户填。
# 注意末尾不带 /embeddings：调用方按 OpenAI 协议自己拼 `{base}/embeddings`，
# 这里写上去会变成 /embeddings/embeddings。
VENDOR_TYPE_API_BASE: dict[str, dict[str, str]] = {
    "qwen": {
        MODEL_TYPE_EMBEDDING: (
            "https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        ),
    },
}

# 上面那些模板里的占位符要怎么填
VENDOR_API_BASE_VARS: dict[str, dict[str, list[ApiBaseVar]]] = {
    "qwen": {
        MODEL_TYPE_EMBEDDING: [
            ApiBaseVar(
                name="WorkspaceId",
                label="百炼业务空间 ID",
                hint="形如 llm-xxxxxxxxxxxx，在百炼控制台的业务空间详情里",
                doc_url=(
                    "https://bailian.console.aliyun.com/cn-beijing?tab=api#/api/"
                    "?type=app&url=2782167"
                ),
            ),
        ],
    },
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


def _api_base_var_payload(var: ApiBaseVar) -> dict:
    return {
        "name": var.name,
        "label": var.label,
        "hint": var.hint,
        "doc_url": var.doc_url,
    }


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
        # 这一类上有专属地址就用它，否则用厂商级的公共地址
        api_base = VENDOR_TYPE_API_BASE.get(key, {}).get(model_type, vendor.api_base)
        api_base_vars = VENDOR_API_BASE_VARS.get(key, {}).get(model_type, [])
        result.append(
            {
                "value": key,
                "label": vendor.label,
                # 选完厂商前端直接把这个填进「接口地址」输入框
                "api_base": api_base,
                # 地址里带占位符时，前端要为每一项给一个输入框，填完再拼成最终地址
                "api_base_vars": [_api_base_var_payload(v) for v in api_base_vars],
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
