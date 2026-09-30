"""思考深度 → 厂商生成参数。

四个档位（off / fast / normal / deep，对应前端的「关闭 / 快速 / 标准 / 深度」）
翻译成各家自己的请求参数。

**数据在 `model_catalog.THINKING_PROFILES` 里，这里只有一段通用翻译逻辑。**
这样加一家厂商只需要改数据，不用动代码 —— 之前这段逻辑散在
`artifact_service` 里，是 8 个厂商私有函数 + 8 个分支。

为什么放独立模块而不是塞进 `artifact_service`：
- 产物生成只该关心「怎么产出」，「各家模型支持什么思考参数」是模型目录的知识；
- `model_catalog` 是纯数据（只有 dataclass，没有业务逻辑），
  翻译逻辑放那里会把数据文件变成代码文件。

各家的参数形态差异很大，几个典型：
- 阿里云 `enable_thinking` + `thinking_budget`，四档齐全
- 智谱 `thinking.type` + `reasoning_effort`，且 GLM-5.3 **不能关**（要降级）
- 火山只有 `thinking.type` 的开 / 关 / auto 三档
- Kimi 三个模型三种行为，k2.7-code **什么都不发**
- 硅基流动 `thinking_budget` **上限只有 32768**（别家 65536）
"""
from __future__ import annotations

import json
from typing import Optional

from app.services.model_catalog import THINKING_PROFILES, THINKING_VENDOR_ALIASES

# 默认档位。这些产物都是「照着正文重新组织」，不需要推理；而多数模型
# 默认是开着思考的（qwen3.8-max 的 reasoning_effort 默认 xhigh），
# 不显式关掉会让用户对着转圈等好几分钟。
THINKING_DEFAULT = "off"

# 四个档位的取值，顺序与前端一致
THINKING_LEVELS: tuple[str, ...] = ("off", "fast", "normal", "deep")


def thinking_body(
    level: Optional[str], *, vendor: str = "qwen", model: str = ""
) -> dict:
    """把思考深度档位翻译成厂商自己的生成参数。

    返回的字典直接并进请求体（各家调用链都是 `body.update(extra_body)`）。
    未知档位按默认档处理；还没支持的厂商沿用阿里云那套 ——
    OpenAI 兼容端点对不认识的键一般是忽略而非报错。
    """
    key = level if level in THINKING_LEVELS else THINKING_DEFAULT
    name = (vendor or "").lower()
    profile = THINKING_PROFILES.get(THINKING_VENDOR_ALIASES.get(name, name))
    if profile is None:
        profile = THINKING_PROFILES["qwen"]
    return profile.params_for(key, model)

def describe(*, vendor: str, model: str) -> dict:
    """这个模型的思考深度能不能调、调了有没有区别。

    给前端用：不能调的模型要在界面上把档位置灰，而不是让用户白选一场。

    返回：
    - `adjustable`：False 表示任何档位都不发参数（模型不支持，或强制思考且
      没有强度档位）—— 界面应当禁用整个档位选择器。
    - `levels`：真正互不相同的档位。只有两个值时说明「该模型只支持开关」，
      中间档位效果相同 —— 界面保留可点但给一句提示。
    - `note`：给人看的说明，没有特殊情况时为空串。
    """
    profile = THINKING_PROFILES.get(THINKING_VENDOR_ALIASES.get(
        (vendor or "").lower(), (vendor or "").lower()))

    if profile is None or not profile.supports(model):
        return {
            "adjustable": False,
            "levels": [],
            "note": "该模型不支持调整思考深度，将按模型默认行为运行",
        }

    params = [profile.params_for(lv, model) for lv in THINKING_LEVELS]
    if not any(params):
        return {
            "adjustable": False,
            "levels": [],
            "note": "该模型思考始终开启且无法调整，将按模型默认行为运行",
        }

    # 四个档位去重：剩下的就是「调了确实不一样」的那些
    seen: set[str] = set()
    levels: list[str] = []
    for lv, prm in zip(THINKING_LEVELS, params):
        key = json.dumps(prm, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            levels.append(lv)

    if len(levels) == 1:
        return {
            "adjustable": False,
            "levels": levels,
            "note": "该模型只有一种思考行为，调整档位不会有变化",
        }
    if len(levels) == 2:
        return {
            "adjustable": True,
            "levels": levels,
            "note": "该模型只支持开关思考，中间档位的效果相同",
        }
    return {"adjustable": True, "levels": levels, "note": ""}
