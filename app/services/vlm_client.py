"""
画面理解：把视频抽出的帧交给厂商的在线多模态模型，换成能被检索命中的中文描述。

模型一律不在本地跑，走各家厂商的在线 API。当前支持的四家（通义千问 VL、智谱
GLM-4V、火山豆包 vision、OpenAI）接口都兼容 OpenAI 的 chat/completions 多模态
消息格式——content 里混排 text 与 image_url，图片用 base64 的 data URL 传，
所以这里只有一套请求逻辑，厂商之间的差异收敛成「地址 + 模型 + 密钥」三项配置。

厂商与开关都由导入向导决定（前端「解析策略 -> 视觉 / 媒体处理 -> 多模态厂商」），
用哪家、以及该家下的哪一个模型都由向导选，取法见 `resolve_vendor`。
只在 worker 里被用到（经 `video_processor`）。
"""
import base64
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx

from app.core.config import settings
from app.services import dashscope_client, volces_client, zhipu_client

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Vendor:
    """一家厂商的固定信息：官方地址与配置项前缀。"""

    key: str
    label: str
    # 官方接口地址（OpenAI 兼容风格，末尾不带 /）。配置里填了 API_BASE 就用配置的
    api_base: str


# 键即厂商标识，会写进 ai_models.vendor，也是前端 logo 的文件名
# （enjiu-mind-frontend/public/vendors/<键>.svg）。
# 注意：视频深度解析那条链路的「多模态厂商」下拉（前端 add-data-wizard/schema.ts）
# 只列了前四家——那条路要在后端配 VLM_<厂商>_API_KEY，和模型中心不是同一套配置。
VENDORS: dict[str, Vendor] = {
    "qwen": Vendor(
        "qwen", "阿里通义千问", "https://dashscope.aliyuncs.com/compatible-mode/v1"
    ),
    "zhipu": Vendor("zhipu", "智谱 GLM", "https://open.bigmodel.cn/api/paas/v4"),
    # label 是产品口径的显示名（厂商标识仍是 doubao，与 logo 文件名、目录键一致）
    "doubao": Vendor(
        "doubao", "火山引擎", "https://ark.cn-beijing.volces.com/api/v3"
    ),
    "deepseek": Vendor("deepseek", "DeepSeek", "https://api.deepseek.com/v1"),
    # 国内站；国际站是 https://api.moonshot.ai/v1，两边的密钥不通用
    "moonshot": Vendor("moonshot", "月之暗面 Kimi", "https://api.moonshot.cn/v1"),
    "hunyuan": Vendor(
        # 走腾讯 TokenHub（MaaS 统一网关）的 OpenAI 兼容端点；模型 ID 与官方一致
        # （hy3 / hy4-preview / hy-vision-2.0-instruct / hunyuan-t1-vision-20250916 /
        # hunyuan-turbos-vision-video-20250728），鉴权用 Bearer API Key
        "hunyuan", "腾讯混元", "https://tokenhub.tencentmaas.com/v1"
    ),
    "siliconflow": Vendor(
        "siliconflow", "硅基流动", "https://api.siliconflow.cn/v1"
    ),
    # 国内站；国际站是 https://api.minimax.io/v1
    "minimax": Vendor("minimax", "MiniMax", "https://api.minimaxi.com/v1"),
    # 千帆 v2 版推理接口兼容 OpenAI 规范，鉴权用千帆的 API Key。
    # 目前只在模型中心的深度思考那一类里出现（见 VENDOR_MODELS），
    # 视频画面理解那条链路没有 VLM_BAIDU_* 配置，resolve_vendor 会判定未就绪
    "baidu": Vendor("baidu", "百度千帆", "https://qianfan.baidubce.com/v2"),
}

DEFAULT_VENDOR = "qwen"


@dataclass(frozen=True)
class VendorConfig:
    """一次调用要用到的全部厂商参数。"""

    key: str
    label: str
    api_base: str
    model: str
    api_key: str

    @property
    def endpoint(self) -> str:
        return f"{self.api_base.rstrip('/')}/chat/completions"

    @property
    def is_ready(self) -> bool:
        """密钥和模型都得有：豆包的「模型」是控制台里的接入点 ID，没有默认值。"""
        return bool(self.api_key and self.model)


def normalize_vendor(value: object) -> str:
    """把前端传来的厂商值归一化，认不出的一律回落到配置里的默认厂商。"""
    key = str(value or "").strip().lower()
    if key in VENDORS:
        return key
    fallback = settings.VLM_VENDOR.strip().lower()
    return fallback if fallback in VENDORS else DEFAULT_VENDOR


# 向导传来的模型名长度上限。模型名是厂商侧的标识符，各家格式不一（有的是控制台里的
# 推理接入点 ID），拿不到权威清单所以不校验合法性，只挡住明显异常的输入。
MAX_MODEL_LEN = 200


def normalize_model(value: object) -> str:
    """把向导选的模型名归一化。

    空值 / 非字符串一律回落成空串，含义是「用服务端为该厂商配置的模型」，
    由 `resolve_vendor` 去取 VLM_<厂商>_MODEL——保持向导加模型选择之前的行为。
    """
    if not isinstance(value, str):
        return ""
    return value.strip()[:MAX_MODEL_LEN]


def resolve_vendor(
    vendor: object, *, model: object = None, record: object = None
) -> VendorConfig:
    """厂商标识 -> 完整配置。

    **凭据只认模型中心登记的那条记录**（`record`，即 `AiModel`）：接口地址、密钥、
    模型名都取记录里用户填的值 —— 用户在「模型中心 → 视觉理解」里填的就是要用的，
    不再读 `VLM_<厂商>_*` 环境变量（那几组字段现在只服务于工作流 LLM 节点自己的
    环境变量兜底，与知识库这条链路无关）。

    记录里没填接口地址时回落厂商内置地址（`VENDORS` 里的 base）；没给 record
    就视为未配置，由 `is_ready` 判定，上层跳过画面理解。

    `model` 是导入向导选的模型名（advanced.vlmModel）：给了就用它，没给才用记录里的
    模型名。
    """
    key = normalize_vendor(vendor)
    meta = VENDORS[key]
    return VendorConfig(
        key=key,
        label=meta.label,
        api_base=str(getattr(record, "api_base", "") or "").strip() or meta.api_base,
        model=normalize_model(model) or normalize_model(getattr(record, "model_name", "")),
        api_key=str(getattr(record, "api_key", "") or "").strip(),
    )


def is_configured(
    vendor: object, *, model: object = None, record: object = None
) -> bool:
    """这家厂商配齐了没有（地址 + 密钥 + 模型名都有）。没配齐时上层跳过画面理解，只做文案。

    record 是模型中心登记的那条视觉模型记录 —— 凭据只从它来，不读环境变量。
    """
    return resolve_vendor(vendor, model=model, record=record).is_ready


def missing_settings(config: VendorConfig) -> list[str]:
    """这条配置还缺哪几项，用于把「为什么跳过」写清楚。

    凭据只从模型中心登记记录来，所以缺的就是「记录里没填 API Key / 模型名」，
    这里给人话的项名，由调用方拼进「请到模型中心登记」的提示里。
    """
    missing: list[str] = []
    if not config.api_key:
        missing.append("API Key")
    if not config.model:
        missing.append("模型名")
    return missing


def _data_url(frame_path: Path) -> str:
    """把帧读成 data URL。四家都认这种内联图片，省得先把帧传到对象存储。"""
    encoded = base64.b64encode(frame_path.read_bytes()).decode("ascii")
    suffix = frame_path.suffix.lower()
    mime = "image/png" if suffix == ".png" else "image/jpeg"
    return f"data:{mime};base64,{encoded}"


def _build_payload(config: VendorConfig, frame_paths: list[Path], prompt: str) -> dict:
    """拼 chat/completions 的请求体：一段提示词 + 若干张图。"""
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for frame_path in frame_paths:
        content.append(
            {"type": "image_url", "image_url": {"url": _data_url(frame_path)}}
        )
    return {
        "model": config.model,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": settings.VLM_MAX_TOKENS,
        # 不传 temperature：几家厂商对取值范围的要求不一致，用各自的默认值最稳
        "stream": False,
    }


def _parse_answer(payload: Any) -> str:
    """从响应里取出文字。content 可能是字符串，也可能是分段列表。"""
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices:
        raise RuntimeError(f"多模态服务没有返回 choices：{str(payload)[:200]}")

    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None

    if isinstance(content, list):
        parts = [
            str(item.get("text", ""))
            for item in content
            if isinstance(item, dict) and item.get("type") in (None, "text")
        ]
        content = "".join(parts)
    text = str(content or "").strip()
    if not text:
        raise RuntimeError("多模态服务返回了空描述")
    return text


def _request(config: VendorConfig, payload: dict) -> str:
    """发一次请求。网络错误与非 2xx 都转成带上下文的 RuntimeError。"""
    try:
        response = httpx.post(
            config.endpoint,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {config.api_key}",
            },
            json=payload,
            timeout=settings.VLM_TIMEOUT,
        )
        response.raise_for_status()
        return _parse_answer(response.json())
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            f"{config.label} 返回 {exc.response.status_code}："
            f"{exc.response.text.strip()[:300]}"
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"{config.label} 不可达（{config.endpoint}）：{exc}") from exc
    except ValueError as exc:  # json 解析失败
        raise RuntimeError(f"{config.label} 返回的不是 JSON：{exc}") from exc


def describe_frames(
    frame_paths: list[Path],
    *,
    vendor: object = None,
    prompt: Optional[str] = None,
    model: object = None,
    record: object = None,
) -> str:
    """把若干帧描述成一段中文文字。

    model 是向导选的模型名，留空则用模型中心记录里的模型名、再不然用服务端为该厂商
    配置的那个；record 是模型中心登记的那条视觉模型记录，给了就用它填的接口地址与
    密钥（用户不用去配 .env）。

    调的是公网接口，抖一下很常见，所以带几次重试（VLM_MAX_RETRIES）；
    重试用完仍失败就把异常抛给调用方，由它决定是跳过这个窗口还是让任务失败。
    """
    if not frame_paths:
        raise RuntimeError("没有帧可以描述")

    config = resolve_vendor(vendor, model=model, record=record)
    if not config.is_ready:
        raise RuntimeError(
            f"{config.label} 的画面理解没配齐（缺 "
            + "、".join(missing_settings(config))
            + "）：请在「模型中心 → 视觉理解」登记该厂商的视觉模型并填写 API Key"
        )

    # 阿里云百炼（aliyuncs.com —— 登记成 `.../api/v1` 或 `.../compatible-mode/v1`
    # 都一样）走 DashScope SDK 的多模态路径；智谱端点（open.bigmodel.cn）走智谱
    # SDK；火山端点（ark.cn-beijing.volces.com）走火山 Ark SDK（responses API）；
    # 其余厂商仍用下面的 OpenAI 请求。按地址判断，不硬编码厂商。
    use_dashscope = dashscope_client.is_dashscope_base(config.api_base)
    use_zhipu = (not use_dashscope) and zhipu_client.is_zhipu_base(config.api_base)
    use_volces = (
        (not use_dashscope)
        and (not use_zhipu)
        and volces_client.is_volces_base(config.api_base)
    )
    prompt_text = prompt or settings.VLM_PROMPT
    payload = (
        None
        if (use_dashscope or use_zhipu or use_volces)
        else _build_payload(config, frame_paths, prompt_text)
    )
    attempts = max(0, settings.VLM_MAX_RETRIES) + 1
    for attempt in range(1, attempts + 1):
        try:
            if use_dashscope:
                text = dashscope_client.multimodal_describe(
                    frame_paths,
                    prompt_text,
                    model=config.model,
                    api_key=config.api_key,
                    api_base=config.api_base,
                    max_tokens=settings.VLM_MAX_TOKENS,
                )
            elif use_zhipu:
                text = zhipu_client.multimodal_describe(
                    frame_paths,
                    prompt_text,
                    model=config.model,
                    api_key=config.api_key,
                    api_base=config.api_base,
                    max_tokens=settings.VLM_MAX_TOKENS,
                )
            elif use_volces:
                text = volces_client.multimodal_describe(
                    frame_paths,
                    prompt_text,
                    model=config.model,
                    api_key=config.api_key,
                    api_base=config.api_base,
                    max_tokens=settings.VLM_MAX_TOKENS,
                )
            else:
                text = _request(config, payload)
            log.debug(
                "画面理解成功：厂商=%s 模型=%s 帧数=%d 描述长度=%d",
                config.key,
                config.model,
                len(frame_paths),
                len(text),
            )
            return text
        except RuntimeError:
            if attempt >= attempts:
                raise
            # 退避一下再试：厂商侧限流时立刻重试只会继续被拒
            wait = attempt * 2
            log.warning(
                "画面理解第 %d/%d 次失败，%ds 后重试（厂商=%s 帧数=%d）",
                attempt,
                attempts,
                wait,
                config.key,
                len(frame_paths),
                exc_info=True,
            )
            time.sleep(wait)
    raise RuntimeError("画面理解重试用尽")  # pragma: no cover - 循环内必然 return 或 raise
