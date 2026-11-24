"""
文档配图的深度理解：调多模态厂商 API，把插图读成可检索的文字。

与 `picture_ocr` 的分工：
- `picture_ocr` 只认图里的**字**，本地跑、免费、恒开；
- 本模块理解图的**内容**，走厂商在线 API、按量计费，由导入向导勾选才做
  （解析策略 -> 视觉 -> 启用深度识图）。

两种方式可同时开启，各自产出一段文字，都并进正文：
- `visual_semantic` 视觉语义描述：这张图画了什么（流程图、示意图、照片）
- `chart_data` 图表数据还原：把折线图 / 柱状图读成 Markdown 表格

厂商与调用细节全部复用 `vlm_client`（视频画面理解用的是同一套），
所以这里只有提示词、模式解析和一个成本闸门。
"""
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

from app.core.config import settings
from app.services import vlm_client

log = logging.getLogger(__name__)

# 取值与前端 advanced.imageParse 数组里的元素一致
MODE_VISUAL_SEMANTIC = "visual_semantic"
MODE_CHART_DATA = "chart_data"
MODES = (MODE_VISUAL_SEMANTIC, MODE_CHART_DATA)

MODE_LABELS = {
    MODE_VISUAL_SEMANTIC: "视觉语义描述",
    MODE_CHART_DATA: "图表数据还原",
}

# 两种模式各自的提示词。都要求「只描述看得见的」，避免模型编造细节污染检索
PROMPTS = {
    MODE_VISUAL_SEMANTIC: (
        "这是一份文档里插的一张图片。请用中文客观描述图中的内容："
        "画的是什么、有哪些关键元素与它们的关系、图中出现的文字标注。"
        "如果是流程图或结构图，按顺序说清各步骤或各部分的关系。"
        "只描述看得见的内容，不要推测用途、不要评价，不要说「这张图片」之类的套话。"
        "控制在 200 字以内。"
    ),
    MODE_CHART_DATA: (
        "这是一份文档里插的一张图表。请把它还原成 Markdown 表格："
        "第一行是表头（含坐标轴名称与单位），后面每行是一个数据点。"
        "表格之后用一句话说明图表类型与它反映的趋势。"
        "数值以图中标注为准，没有明确标注的按坐标轴刻度估读并在该单元格后加「(估)」。"
        "如果这张图不是数据图表（例如照片、流程图、示意图），只回答「非图表」四个字。"
    ),
}

# chart_data 模式下模型判定「这不是图表」时的回答，遇到就丢弃这条结果
_NOT_A_CHART = "非图表"


@dataclass(frozen=True)
class PictureUnderstanding:
    """一张图理解出来的文字。一张图可能同时有语义描述和图表数据两条。"""

    image_path: Path
    mode: str
    text: str

    @property
    def label(self) -> str:
        return MODE_LABELS.get(self.mode, self.mode)


@dataclass
class UnderstandingResult:
    """一次配图理解的汇总，用于日志与 Markdown 追加。"""

    items: list[PictureUnderstanding] = field(default_factory=list)
    # 给 Markdown 用的提示（超限、失败张数之类）
    notes: list[str] = field(default_factory=list)
    calls: int = 0
    failures: int = 0


def normalize_modes(value: object) -> list[str]:
    """把向导传来的 imageParse 归一化成模式列表。

    前端是多选数组；为兼容老数据也认单个字符串。认不出的取值直接丢掉，
    空列表表示不做深度理解（只做 OCR 取字）。
    """
    if isinstance(value, str):
        raw: Sequence[object] = [value]
    elif isinstance(value, (list, tuple)):
        raw = value
    else:
        return []

    picked: list[str] = []
    for item in raw:
        key = str(item or "").strip().lower()
        # 老版本前端的 text_only 就是「只做 OCR」，等价于不选任何深度理解
        if key in MODES and key not in picked:
            picked.append(key)
    return picked


def options_from_config(config: dict) -> tuple[list[str], str, str]:
    """从向导传下来的 config 里取出（配图理解模式列表，多模态厂商，视觉模型）。

    这三项挂在 advanced 下（imageParse / vlmVendor / vlmModel），也认平铺写法。
    模型名留空表示用服务端为该厂商配置的模型。
    """
    raw_advanced = config.get("advanced")
    advanced = raw_advanced if isinstance(raw_advanced, dict) else {}

    def pick(name: str) -> object:
        return advanced.get(name, config.get(name))

    raw_modes = pick("imageParse")
    # 未传按产品默认开启两种深度理解；显式空数组表示只做 OCR
    modes = normalize_modes(raw_modes) if raw_modes is not None else list(MODES)
    return (
        modes,
        vlm_client.normalize_vendor(pick("vlmVendor")),
        vlm_client.normalize_model(pick("vlmModel")),
    )


def understand_pictures(
    image_paths: list[Path],
    *,
    modes: list[str],
    vendor: str,
    model: str = "",
    record: object = None,
) -> UnderstandingResult:
    """按选定的模式逐张理解配图。

    model 是向导选的模型名；record 是模型中心登记的那条视觉模型记录——
    给了它就优先用记录里的接口地址与密钥（用户在模型中心填的，不用碰 .env），
    没给才回落服务端 `VLM_<厂商>_*` 配置。

    单张图、单个模式失败只跳过并记账——公网接口抖动不该让整篇文档导入失败。
    全部调用都失败则抛异常：那通常是密钥或模型配错了，不该产出一个
    「看起来成功、其实没有任何理解结果」的任务。
    """
    result = UnderstandingResult()
    if not image_paths or not modes:
        return result

    if not vlm_client.is_configured(vendor, model=model, record=record):
        config = vlm_client.resolve_vendor(vendor, model=model, record=record)
        note = (
            f"模型中心里没有可用的 {config.label} 视觉模型"
            f"（缺 {'、'.join(vlm_client.missing_settings(config))}），"
            f"已跳过配图深度理解；请在「模型中心 → 视觉理解」登记该厂商的模型并填写 API Key。"
        )
        result.notes.append(note)
        log.warning("配图深度理解已勾选但厂商未配齐，跳过：厂商=%s", config.key)
        return result

    max_calls = max(1, settings.PICTURE_VLM_MAX_CALLS)
    for image_path in image_paths:
        for mode in modes:
            if result.calls >= max_calls:
                result.notes.append(
                    f"配图深度理解已达调用上限 {max_calls} 次，其余配图未处理；"
                    f"可调大 PICTURE_VLM_MAX_CALLS。"
                )
                log.info("配图理解达到调用上限 %d，剩余跳过", max_calls)
                return result

            result.calls += 1
            try:
                text = vlm_client.describe_frames(
                    [image_path], vendor=vendor, model=model, prompt=PROMPTS[mode], record=record
                )
            except RuntimeError:
                result.failures += 1
                log.warning(
                    "配图理解失败，已跳过：%s 模式=%s",
                    image_path.name,
                    mode,
                    exc_info=True,
                )
                continue

            cleaned = text.strip()
            # 图表模式下模型说「非图表」时不要留这条，否则正文里全是废话
            if mode == MODE_CHART_DATA and _NOT_A_CHART in cleaned and len(cleaned) <= 12:
                continue
            if cleaned:
                result.items.append(
                    PictureUnderstanding(image_path=image_path, mode=mode, text=cleaned)
                )

    if result.failures and not result.items:
        raise RuntimeError(
            f"配图深度理解全部失败（{result.failures} 次调用），"
            f"请检查多模态厂商的密钥、模型与网络"
        )
    if result.failures:
        result.notes.append(f"有 {result.failures} 次配图理解失败，已跳过对应图片。")

    log.info(
        "配图深度理解完成：图片=%d 模式=%s 产出=%d 调用=%d 失败=%d 厂商=%s 模型=%s",
        len(image_paths),
        ",".join(modes),
        len(result.items),
        result.calls,
        result.failures,
        vendor,
        vlm_client.resolve_vendor(vendor, model=model, record=record).model or "<未选>",
    )
    return result
