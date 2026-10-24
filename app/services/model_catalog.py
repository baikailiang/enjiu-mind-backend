"""
模型厂商目录：选完厂商后自动带出接口地址与可选模型。

这里是**唯一的一份**厂商清单，前端的下拉框、自动填充的 URL、模型名候选全部从
`GET /models/vendors` 拿，不在前端再抄一份。

地址与厂商标识沿用项目里已经在用的那套（`vlm_client.VENDORS`）：视觉模型的地址
和大语言模型是同一个 base（都是各家的 OpenAI 兼容端点），向量模型多数厂商也走
同一个 base，只有模型名不同，所以按「用途 -> 厂商 -> 推荐模型」三层组织。
"""
from dataclasses import dataclass, field

from app.core.config import settings
from app.models.ai_model import (
    DEPLOY_TYPE_LOCAL,
    MODEL_TYPE_EMBEDDING,
    MODEL_TYPE_LLM,
    MODEL_TYPE_RERANK,
    MODEL_TYPE_VLM,
)
from app.services import vlm_client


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


@dataclass(frozen=True)
class ThinkingProfile:
    """一家厂商「思考深度档位 → 请求参数」的映射。

    翻译逻辑是通用的（见 `thinking_params.py`），**差异全在这份数据里** ——
    加一家厂商只需要在 THINKING_PROFILES 里加一条，不用改代码。
    这也是为什么它放在厂商目录里：和「这家有哪些模型」挨着，
    两者的支持范围本来就该一起维护。

    四个档位固定是 off / fast / normal / deep（对应前端的
    关闭 / 快速 / 标准 / 深度）。

    - `gears`：档位 → 请求参数，命中即整份并进请求体。
    - `by_model`：按**模型名前缀**覆盖 gears，命中即整份替换 gears。
      用于「同一家厂商不同模型能力不同」的情况（智谱 / Kimi / 混元都是）。
    - `models`：只对这些**模型名前缀**生效；空元组表示不限模型。
      用于「这家只有部分模型支持调思考」的情况（MiniMax / 百度）。
      不命中时返回空参数 —— 等于沿用厂商默认，不会报错。
    """

    gears: dict[str, dict]
    by_model: dict[str, dict[str, dict]] = field(default_factory=dict)
    models: tuple[str, ...] = ()

    def supports(self, model: str) -> bool:
        """这个模型能不能调思考深度（`models` 闸门是否放行）。"""
        if not self.models:
            return True
        return (model or "").lower().startswith(self.models)

    def params_for(self, level: str, model: str) -> dict:
        """取某个档位在某个模型下该发的参数。"""
        name = (model or "").lower()
        if not self.supports(name):
            return {}
        for prefix, gears in self.by_model.items():
            if name.startswith(prefix):
                return dict(gears.get(level, gears.get("off", {})))
        return dict(self.gears.get(level, self.gears.get("off", {})))


# 各厂商的思考深度能力。依据各家官方文档，逐条核过（见 tests/test_summary_service.py）。
#
# 这里只登记**有差异**的部分：
# - 阿里云 / DeepSeek / 硅基流动：四档一一对应，一份 gears 就够
# - 智谱 / Kimi / 混元：同家不同模型能力不同 → by_model
# - MiniMax / 百度：只有部分模型支持 → models 做闸门
THINKING_PROFILES: dict[str, ThinkingProfile] = {
    # 阿里云百炼：enable_thinking + thinking_budget，四档齐全
    "qwen": ThinkingProfile(gears={
        "off": {"enable_thinking": False},
        "fast": {"enable_thinking": True, "thinking_budget": 4096},
        "normal": {"enable_thinking": True, "thinking_budget": 16384},
        "deep": {"enable_thinking": True, "thinking_budget": 65536},
    }),

    # 智谱：thinking.type 管开关、reasoning_effort 管强度。
    # 硬约束：GLM-5.3 不再支持 disabled（传了报错），GLM-4.7 强制思考，
    # 且 reasoning_effort 只有 5.2 及以上认 —— 所以按模型分三份。
    "zhipu": ThinkingProfile(
        # 兜底（glm-5 等）：只有开关，没有强度
        gears={
            "off": {"thinking": {"type": "disabled"}},
            "fast": {"thinking": {"type": "enabled"}},
            "normal": {"thinking": {"type": "enabled"}},
            "deep": {"thinking": {"type": "enabled"}},
        },
        by_model={
            # 5.2 及以上：开关 + 三档强度
            "glm-5.2": {
                "off": {"thinking": {"type": "disabled"}},
                "fast": {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
                "normal": {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
                "deep": {"thinking": {"type": "enabled"}, "reasoning_effort": "max"},
            },
            # 5.3：不能关，只认 low/high/max —— 「关闭」降级成最低强度
            "glm-5.3": {
                "off": {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
                "fast": {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
                "normal": {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
                "deep": {"thinking": {"type": "enabled"}, "reasoning_effort": "max"},
            },
            # 4.7：强制思考，且不在 reasoning_effort 的支持列表里
            "glm-4.7": {
                "off": {"thinking": {"type": "enabled"}},
                "fast": {"thinking": {"type": "enabled"}},
                "normal": {"thinking": {"type": "enabled"}},
                "deep": {"thinking": {"type": "enabled"}},
            },
        },
    ),

    # 火山方舟：只有 thinking.type 三档（enabled / disabled / auto），没有强度
    "doubao": ThinkingProfile(gears={
        "off": {"thinking": {"type": "disabled"}},
        "fast": {"thinking": {"type": "disabled"}},
        "normal": {"thinking": {"type": "auto"}},
        "deep": {"thinking": {"type": "enabled"}},
    }),

    # DeepSeek：默认开启思考，开关 + 三档强度，四档一一对应
    "deepseek": ThinkingProfile(gears={
        "off": {"thinking": {"type": "disabled"}},
        "fast": {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
        "normal": {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
        "deep": {"thinking": {"type": "enabled"}, "reasoning_effort": "max"},
    }),

    # Kimi：三个模型三种行为
    "moonshot": ThinkingProfile(
        # 兜底（k2.6 等）：只有开关
        gears={
            "off": {"thinking": {"type": "disabled"}},
            "fast": {"thinking": {"type": "enabled"}},
            "normal": {"thinking": {"type": "enabled"}},
            "deep": {"thinking": {"type": "enabled"}},
        },
        by_model={
            # k3：不支持 thinking 参数，只能用顶层 reasoning_effort 调强度
            "kimi-k3": {
                "off": {"reasoning_effort": "low"},
                "fast": {"reasoning_effort": "low"},
                "normal": {"reasoning_effort": "high"},
                "deep": {"reasoning_effort": "max"},
            },
            # k2.7-code：思考始终开启、没有强度档位 —— 什么都不发
            "kimi-k2.7-code": {"off": {}, "fast": {}, "normal": {}, "deep": {}},
        },
    ),

    # MiniMax：只有 M3.1-Flash-Preview 支持调 effort，且**关不掉**
    "minimax": ThinkingProfile(
        models=("minimax-m3.1",),
        gears={
            "off": {"reasoning_effort": "low"},
            "fast": {"reasoning_effort": "low"},
            "normal": {"reasoning_effort": "medium"},
            "deep": {"reasoning_effort": "max"},
        },
    ),

    # 百度千帆：**默认关闭思考**，用开关 + thinking_budget。
    #
    # 官方文档只说「最大值 = 各模型支持的思维链长度」，没给具体数字，
    # 所以这里按实测数据把各模型的上限写死 —— 上限不同就必须按模型分档，
    # 否则「深度」这一档会超出小模型的限制被拒。
    #   ERNIE 5.1 / 5.0   思维链 60K
    #   ERNIE 4.5 Turbo   思维链 12K
    "baidu": ThinkingProfile(
        models=("ernie-5", "ernie-4.5-turbo"),
        # 兜底：ernie-5 系列，上限 60K
        gears={
            "off": {"thinking": {"type": "disabled"}},
            "fast": {"thinking": {"type": "enabled"}, "thinking_budget": 4096},
            "normal": {"thinking": {"type": "enabled"}, "thinking_budget": 16384},
            "deep": {"thinking": {"type": "enabled"}, "thinking_budget": 60000},
        },
        by_model={
            # 4.5 Turbo 只有 12K，三档都要压在 12000 以内
            "ernie-4.5-turbo": {
                "off": {"thinking": {"type": "disabled"}},
                "fast": {"thinking": {"type": "enabled"}, "thinking_budget": 4096},
                "normal": {"thinking": {"type": "enabled"}, "thinking_budget": 8192},
                "deep": {"thinking": {"type": "enabled"}, "thinking_budget": 12000},
            },
        },
    ),

    # 腾讯混元（TokenHub）：档位随模型不同 —— hy3 支持 low/high（无 max），
    # hy4-preview 只支持 high/none（没有可调的中间档）
    "hunyuan": ThinkingProfile(
        gears={
            "off": {"thinking": {"type": "disabled"}},
            "fast": {"thinking": {"type": "enabled"}},
            "normal": {"thinking": {"type": "enabled"}},
            "deep": {"thinking": {"type": "enabled"}},
        },
        by_model={
            "hy3": {
                "off": {"thinking": {"type": "disabled"}},
                "fast": {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
                "normal": {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
                "deep": {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
            },
        },
    ),

    # 硅基流动：开关 + thinking_budget，但**上限只有 32768**（别家是 65536）
    "siliconflow": ThinkingProfile(gears={
        "off": {"enable_thinking": False},
        "fast": {"enable_thinking": True, "thinking_budget": 4096},
        "normal": {"enable_thinking": True, "thinking_budget": 16384},
        "deep": {"enable_thinking": True, "thinking_budget": 32768},
    }),
}

# 厂商标识的别名：模型中心里可能写成别的形式，翻译前先归一。
# 值必须出现在 THINKING_PROFILES 的键里。
THINKING_VENDOR_ALIASES: dict[str, str] = {
    "volces": "doubao",
    "volcengine": "doubao",
    "kimi": "moonshot",
}


# 各厂商在各类用途下的推荐模型。
#
# 键的有无表示「这家支不支持这一类」：不写这个键就不会出现在该用途的厂商列表里
# （DeepSeek 没有 embedding 接口，就别让它出现在向量模型里）。写了但给空数组，
# 表示「支持，但模型名要用户自己填」——豆包的模型名是控制台里建的推理接入点 ID，
# 硅基流动的是「组织/模型名」的完整串且随上架变动，都属于这种情况。
#
# 向量模型这一类里的 `dimension` 是**服务端自己用的**：登记模型时由
# `dimension_for` 按厂商 + 模型名查出来写进记录（见 ai_model_service），前端既不填
# 也不传。目录里查不到（手填的模型名）时由 settings.EMBEDDING_DIM 兜底。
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
            # 下面这些的 label 就等于模型名：前端还有一份临时候选清单
            # （lib/model-catalog-supplement.ts），两处按模型名去重、以目录为准，
            # label 写成别的会把界面上原本显示的名字改掉。
            #
            # 维度取厂商文档里的**默认档**（不传 dimensions 参数时实际返回的长度）。
            # MRL 的低维向量是高维的截断子集，同一模型不同维度不可混用检索，
            # 要换档得重建索引，所以这里不做成可选项。
            ModelChoice("text-embedding-v4", "text-embedding-v4", 1024),
            ModelChoice("text-embedding-v3", "text-embedding-v3", 1024),
            ModelChoice("text-embedding-v2", "text-embedding-v2", 1536),
            ModelChoice("text-embedding-v1", "text-embedding-v1", 1536),
            ModelChoice("text-embedding-async-v2", "text-embedding-async-v2", 1536),
        ],
        # 重排序目前只开放阿里云百炼。qwen3.7-text-rerank 使用 DashScope 原生
        # `input/parameters` 报文（与 qwen3-rerank 的扁平报文不同），地址取
        # 业务空间端点，完整的 rerank 路径由调用方拼接。
        MODEL_TYPE_RERANK: [
            ModelChoice("qwen3.7-text-rerank", "qwen3.7-text-rerank（推荐）"),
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
            # 固定 1024 档，label 同模型名（与前端那份临时候选保持一致）
            ModelChoice("embedding-2", "embedding-2", 1024),
        ],
    },
    "doubao": {
        # 深度思考与视觉这两类现在给出通用模型名（seed 系列一个模型同时吃文字和
        # 图片，两类指向同一批）；向量这边除了下面这个视觉向量模型，多数时候要填
        # 控制台里的推理接入点 ID（那种名字目录里查不到，维度按 EMBEDDING_DIM 兜底）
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
        MODEL_TYPE_EMBEDDING: [
            # 模型本身支持文本 / 图片 / 视频向量化，但项目里只走文本向量链路
            # （知识库只用文本向量）。默认 2048 档
            ModelChoice("doubao-embedding-vision", "doubao-embedding-vision", 2048),
        ],
    },
    "deepseek": {
        MODEL_TYPE_LLM: [
            ModelChoice("deepseek-flash", "deepseek-flash（快、便宜）"),
            ModelChoice("deepseek-v4-pro", "deepseek-v4-pro（效果最好）"),
        ],
        # 视觉理解：flash 一个模型同时吃文字和图片（官方文档里视觉模型只有
        # flash 接图片输入），所以视觉这一类只列 flash
        MODEL_TYPE_VLM: [
            ModelChoice("deepseek-flash", "deepseek-flash（支持图片输入）"),
        ],
        # 官方没有 embedding 接口，不写 MODEL_TYPE_EMBEDDING
    },
    "moonshot": {
        MODEL_TYPE_LLM: [
            ModelChoice("kimi-k3", "kimi-k3（旗舰，1M 上下文）"),
            ModelChoice("kimi-k2.6", "kimi-k2.6"),
            ModelChoice("kimi-k2.7-code", "kimi-k2.7-code（代码强化）"),
            ModelChoice("kimi-k2.7-code-highspeed", "kimi-k2.7-code-highspeed（代码高速版）"),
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
            # t1-vision 与 turbos-vision-video 用带日期的版本号：TokenHub 上的调用示例
            # 给的就是这两个（对应官方文档的版本化 ID），不带日期的短名不保证能解析
            ModelChoice("hunyuan-t1-vision-20250916", "hunyuan-t1-vision-20250916（深度推理）"),
            ModelChoice(
                "hunyuan-turbos-vision-video-20250728",
                "hunyuan-turbos-vision-video-20250728（支持视频）",
            ),
        ],
        # 不声明 MODEL_TYPE_EMBEDDING：产品上向量模型不开放混元
        # （声明了就会出现在向量模型的厂商列表里，见 VENDOR_MODELS 上方说明）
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
            # 这里必须是**多模态**模型：硅基流动把文本模型和多模态模型混在同一个
            # /chat/completions 上，区别只在 messages[].content——文本模型传字符串，
            # 多模态模型要传 [{type:"text"},{type:"image_url",image_url:{url}}] 数组
            # （见官方「多模态输入」文档）。所以视觉这一类只能列 VL / VLM 系列，
            # 之前这里填的 Qwen/Qwen3.6-35B-A3B 是纯文本 MoE 模型，传图它是不认的。
            ModelChoice("Qwen/Qwen3-VL-32B-Instruct", "Qwen/Qwen3-VL-32B-Instruct（推荐）"),
            ModelChoice("Qwen/Qwen3-VL-8B-Instruct", "Qwen/Qwen3-VL-8B-Instruct（快、便宜）"),
            ModelChoice(
                "Qwen/Qwen3-VL-30B-A3B-Instruct",
                "Qwen/Qwen3-VL-30B-A3B-Instruct（性价比）",
            ),
        ],
        # 不声明 MODEL_TYPE_EMBEDDING：产品上向量模型不开放硅基流动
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
    # 10. 新增百度千帆。声明了对话与向量两类。
    # 注意：这家在文件前面**不能**再写一个 "baidu" 键——同一个字典里的重复键是
    # 后者胜，写在前面那份会被这一份静默盖掉（踩过一次）。
    "baidu": {
        MODEL_TYPE_LLM: [
            ModelChoice("ernie-5.1", "ernie-5.1（效果最好）"),
            ModelChoice("ernie-5.0", "ernie-5.0"),
            # 千帆文本生成里没有裸的 ernie-4.5-turbo：官方模型列表只有
            # -32k / -128k / -20260402 这三个后缀版，所以用 -128k
            ModelChoice("ernie-4.5-turbo-128k", "ernie-4.5-turbo-128k（快、便宜）"),
        ],
        # 千帆 v2 推理接口兼容 OpenAI 规范，向量端点复用 vlm_client 里的公共 base。
        # embedding-v1 固定 384 维；bge-large-zh / bge-large-en 固定 1024 维
        # （均来自千帆官方向量模型表）
        MODEL_TYPE_EMBEDDING: [
            ModelChoice("embedding-v1", "embedding-v1", 384),
            ModelChoice("bge-large-zh", "bge-large-zh", 1024),
            ModelChoice("bge-large-en", "bge-large-en", 1024),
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
# vlm_client.VENDORS 里那个 api_base 是厂商级的、各类用途共用；但有的厂商在某一类
# 上换了域名——千问的向量模型走百炼的工作空间专属地址，和对话/视觉的 dashscope
# 公共地址不是一回事。这种情况只覆盖那一类，别动厂商级的值。
#
# 地址里可以带 `{占位符}`，占位符声明在 VENDOR_API_BASE_VARS 里，由用户填。
#
# 走 OpenAI 兼容接口的厂商注意末尾不带 /embeddings：调用方按该协议自己拼
# `{base}/embeddings`，这里写上去会变成 /embeddings/embeddings。百炼不在此列——
# 阿里云的模型一律走 DashScope SDK，SDK 自己带端点路径，所以下面给的是 SDK 原生
# 端点 `.../api/v1`，让界面上展示的地址与实际调用协议一致（老的
# `.../compatible-mode/v1` 由 dashscope_client / dashscope_embedding_client 的
# 换算层兜住，用户已经填了那种也能落到 SDK）。
VENDOR_TYPE_API_BASE: dict[str, dict[str, str]] = {
    "qwen": {
        # 各类用途都走百炼的工作空间专属地址（WorkspaceId 由用户填），
        # 但**文本生成必须给兼容端点**，其余几类给 SDK 原生端点：
        #
        # 目录里可选的三个 LLM（qwen3.8-max / qwen3.8-flash / qwen3.7-plus）
        # 都是**多模态模型**。官方文档：多模态模型用 SDK 的 Generation.call 调
        # 会直接报 `InvalidParameter: url error`，必须改用
        # MultiModalConversation.call；而这些模型走 `/compatible-mode/v1`
        # 正是官方文档给的用法。所以文本这条给兼容端点，让 llm.py 走
        # OpenAI 兼容流程（判定见 endpoint_router.classify）。
        #
        # 视觉（画面理解）用 MultiModalConversation.call、向量用 TextEmbedding.call，
        # 这两个方法在原生端点上是对的，保持 `/api/v1`。
        MODEL_TYPE_LLM: (
            "https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        ),
        MODEL_TYPE_VLM: (
            "https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1"
        ),
        MODEL_TYPE_EMBEDDING: (
            "https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1"
        ),
        # 重排序同样走 DashScope 原生端点，客户端在后面拼
        # `/services/rerank/text-rerank/text-rerank`
        MODEL_TYPE_RERANK: (
            "https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1"
        ),
    },
}

# 上面那些模板里的占位符要怎么填
def _bailian_workspace_var() -> list[ApiBaseVar]:
    return [
        ApiBaseVar(
            name="WorkspaceId",
            label="百炼业务空间 ID",
            hint="形如 llm-xxxxxxxxxxxx，在百炼控制台的业务空间详情里",
            doc_url=(
                "https://bailian.console.aliyun.com/cn-beijing?tab=api#/api/"
                "?type=app&url=2782167"
            ),
        )
    ]


VENDOR_API_BASE_VARS: dict[str, dict[str, list[ApiBaseVar]]] = {
    "qwen": {
        MODEL_TYPE_LLM: _bailian_workspace_var(),
        MODEL_TYPE_VLM: _bailian_workspace_var(),
        MODEL_TYPE_EMBEDDING: _bailian_workspace_var(),
        MODEL_TYPE_RERANK: _bailian_workspace_var(),
    },
}

# 本地部署的向量模型：走 OpenAI 兼容的 /embeddings 接口，
# Xinference / TEI / vLLM / one-api 都认这套协议。
# 只放 bge-m3 一个——本地这条路径就按「零配置」设计，多给候选反而要用户做选择；
# 和 settings 里的 EMBEDDING_MODEL / EMBEDDING_DIM 默认值保持一致
LOCAL_EMBEDDING_MODELS = [
    ModelChoice("bge-m3", "bge-m3（推荐，多语言）", 1024),
]

# 本地部署时的地址：新增本地向量模型时由前端自动带进表单并直接提交，
# 界面上不露面（用户既不用填也不用核对）。
# 地址本身不写在这里——它是部署信息，换机器 / 换端口只改配置项
# LOCAL_EMBEDDING_API_BASE（环境变量同名），代码不动
LOCAL_API_BASE_PLACEHOLDER = settings.LOCAL_EMBEDDING_API_BASE


def _choice_payload(choice: ModelChoice) -> dict:
    payload = {"value": choice.value, "label": choice.label}
    if choice.dimension:
        payload["dimension"] = choice.dimension
    return payload


def _api_base_var_payload(var: ApiBaseVar) -> dict:
    return {
        "name": var.name,
        "label": var.label,
        "hint": var.hint,
        "doc_url": var.doc_url,
    }


def dimension_for(
    model_type: str, deploy_type: str, vendor: str, model_name: str
) -> int:
    """这个模型实际输出多少维：从目录里按「厂商 + 模型名」查。查不到返回 0。

    维度是模型的物理属性，不是用户可填的配置项：同一个模型名换一家厂商还是那个
    维度，让前端填只会有填错的机会（填错了要到建集合或索引时才炸，离出错的地方
    隔着一整条链路）。所以登记模型时不收这个值，由服务端查出来写进记录；
    目录里查不到（手填的模型名）时返回 0，调用方用 settings.EMBEDDING_DIM 兜底。
    """
    if model_type != MODEL_TYPE_EMBEDDING:
        return 0
    if deploy_type == DEPLOY_TYPE_LOCAL:
        choices = LOCAL_EMBEDDING_MODELS
    else:
        choices = VENDOR_MODELS.get(vendor, {}).get(model_type, [])
    for choice in choices:
        if choice.value == model_name:
            return choice.dimension
    return 0


def vendors_for(model_type: str) -> list[dict]:
    """列出某个用途下可选的云厂商，带接口地址与推荐模型。

    只列在 VENDOR_MODELS 里声明了这一类的厂商，键的含义见 VENDOR_MODELS 上方说明。
    """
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
                "models": [_choice_payload(c) for c in choices],
                "model_hint": VENDOR_MODEL_HINTS.get(key, ""),
            }
        )
    return result


def catalog() -> dict:
    """整份目录：各类用途可选的厂商、模型，以及本地部署的候选。"""
    return {
        "model_types": [
            {
                "value": MODEL_TYPE_EMBEDDING,
                "label": "向量模型",
                "description": "把文本转成向量，供入库与检索使用",
                # 只有向量模型允许本地部署
                "allow_local": True,
                "vendors": vendors_for(MODEL_TYPE_EMBEDDING),
                "local_models": [
                    _choice_payload(c) for c in LOCAL_EMBEDDING_MODELS
                ],
                "local_api_base_placeholder": LOCAL_API_BASE_PLACEHOLDER,
            },
            {
                "value": MODEL_TYPE_LLM,
                # 产品口径叫「深度思考」；value 是和前端约定的标识，不能跟着改
                "label": "深度思考",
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
                # 产品口径叫「视觉理解」；value 同样是约定标识，不能改
                "label": "视觉理解",
                "description": "看懂画面、文档配图与图表理解",
                "allow_local": False,
                "vendors": vendors_for(MODEL_TYPE_VLM),
                "local_models": [],
                "local_api_base_placeholder": "",
            },
            {
                "value": MODEL_TYPE_RERANK,
                "label": "重排序",
                "description": "对检索召回结果做二次排序，提升相关性",
                "allow_local": False,
                "vendors": vendors_for(MODEL_TYPE_RERANK),
                "local_models": [],
                "local_api_base_placeholder": "",
            },
        ]
    }
