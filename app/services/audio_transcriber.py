"""
音频转写：用 FunASR（达摩院 Paraformer）把音频文件转成 Markdown。

只在 worker 进程里被 import（经 `document_parser.parse_document` 的音频 / 视频分支），
模型加载和推理都很重，不该出现在 API 进程里。

流水线是 VAD 切段 -> ASR 识别 -> ct-punc 加标点，模型都由 `AutoModel` 一次装好；
开了说话人识别时再挂一个声纹模型（cam++），FunASR 会给每句标上 spk 编号。
输入统一先用 FFmpeg 转成 16kHz 单声道 WAV，这样 mp3 / m4a / wma / mp4 能不能读
就不取决于 torchaudio 装了哪个后端。

「ASR 精度」和「说话人识别」两项来自导入向导的 advanced.asrModel /
advanced.speakerId，取法见 `options_from_config`：
- 精度档位决定装哪个 ASR 模型（标准 = FUNASR_MODEL，高级 = FUNASR_MODEL_ADVANCED）；
- 说话人识别决定要不要挂 FUNASR_SPK_MODEL，以及正文行首要不要标说话人。
"""
from __future__ import annotations

from app.services import model_env

# 必须在 import funasr 之前：模型经 ModelScope / HuggingFace 下载，
# 仓库地址和缓存目录都是从环境变量读的
model_env.configure()

import logging
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from funasr import AutoModel

from app.core.config import settings
from app.services import ffmpeg_tool
from app.services.transcript import TranscriptSegment

log = logging.getLogger(__name__)

# ASR 精度档位，取值与前端 advanced.asrModel 一致
ASR_TIER_STANDARD = "standard"
ASR_TIER_ADVANCED = "advanced"
ASR_TIER_LABELS = {
    ASR_TIER_STANDARD: "标准",
    ASR_TIER_ADVANCED: "高级",
}

# 高精度模型（SenseVoice 系）会在文本里带 <|zh|><|NEUTRAL|> 这类富转写标记，
# 直接写进 Markdown 会污染正文，统一剥掉。Paraformer 不产这种标记，多跑一次正则无害
_RICH_TAG_RE = re.compile(r"<\|[^|]*\|>")

# 模型按（ASR 模型名，声纹模型名）缓存：这两项都会改变 AutoModel 的构造参数
_models: dict[tuple[str, str], AutoModel] = {}


@dataclass(frozen=True)
class AsrOptions:
    """一次转写的可调项，对应向导「媒体处理」里的 ASR 两项。"""

    # 精度档位：standard / advanced
    tier: str = ASR_TIER_STANDARD
    # 是否做说话人识别（声纹聚类），开启后每句正文前会标上说话人
    speaker_id: bool = False

    @property
    def tier_label(self) -> str:
        return ASR_TIER_LABELS.get(self.tier, ASR_TIER_LABELS[ASR_TIER_STANDARD])


@dataclass
class TranscriptInfo:
    """转写的汇总信息，给上层拼元信息表用。"""

    # 音频时长（秒）。取自识别结果里最后一句的结束时间，没有分段时为 0
    duration: float
    # 识别出的句子数
    segment_count: int
    # 实际使用的模型名（高级档回落时是回落后的那个），写进 Markdown 便于回溯
    model: str
    # 精度档位标签，「标准」/「高级」
    tier_label: str
    # 识别出的说话人数；没开说话人识别（或没识别出来）时为 0
    speaker_count: int


@dataclass
class Transcript:
    """一次转写的完整结果。

    segments 带绝对起止毫秒，既用来渲染 Markdown，也是向量化分块的输入
    （见 `transcript_chunker`）——播放定位就靠它一路传下去。
    """

    segments: list[TranscriptSegment]
    info: TranscriptInfo


def normalize_tier(value: object) -> str:
    """把前端传来的精度值归一化，认不出的一律当标准档。"""
    return (
        ASR_TIER_ADVANCED
        if str(value).strip().lower() == ASR_TIER_ADVANCED
        else ASR_TIER_STANDARD
    )


def options_from_config(config: dict) -> AsrOptions:
    """从向导传下来的 config 里取出（精度档位，是否做说话人识别）。

    前端把整份表单 JSON 化后塞进 config，这两项挂在 advanced 下；
    这里也认平铺写法。两处都没传时按产品默认值：高级档 + 开启说话人识别。
    """
    raw_advanced = config.get("advanced")
    advanced = raw_advanced if isinstance(raw_advanced, dict) else {}

    tier = advanced.get("asrModel", config.get("asrModel"))
    speaker_id = advanced.get("speakerId", config.get("speakerId"))
    return AsrOptions(
        tier=normalize_tier(tier) if tier else ASR_TIER_ADVANCED,
        speaker_id=True if speaker_id is None else bool(speaker_id),
    )


def resolve_asr_model(tier: str) -> str:
    """精度档位 -> 实际 ASR 模型名。高级档留空时沿用标准档模型。"""
    if tier == ASR_TIER_ADVANCED:
        advanced = settings.FUNASR_MODEL_ADVANCED.strip()
        if advanced:
            return advanced
        log.info(
            "未配置 FUNASR_MODEL_ADVANCED，高级档沿用标准档模型 %s", settings.FUNASR_MODEL
        )
    return settings.FUNASR_MODEL


def resolve_spk_model(speaker_id: bool) -> str:
    """要不要挂声纹模型 -> 声纹模型名，空串表示本次不做说话人识别。"""
    if not speaker_id:
        return ""
    name = settings.FUNASR_SPK_MODEL.strip()
    if not name:
        log.warning("未配置 FUNASR_SPK_MODEL，本次不做说话人识别")
    return name


def _get_model(asr_model: str, spk_model: str) -> AutoModel:
    """按（ASR 模型，声纹模型）取模型实例，同一组合复用同一份。

    模型加载要十几秒且常驻内存，每个文件都重建非常慢；但精度档位和说话人识别
    都会改变构造参数，只能一个组合缓存一份。同一批导入通常只用一种组合。
    """
    key = (asr_model, spk_model)
    cached = _models.get(key)
    if cached is not None:
        return cached

    # 只留最近用的那一份：一套模型常驻一两 GB 内存，同时缓存多种组合很容易把
    # worker 撑爆。组合在一批导入里通常是固定的，换组合时重新加载（十几秒）可以接受
    if _models:
        log.info("ASR 模型组合变了，释放上一份：%s", list(_models))
        _models.clear()

    log.info(
        "加载 FunASR 模型：asr=%s vad=%s punc=%s spk=%s hub=%s device=%s ncpu=%s",
        asr_model,
        settings.FUNASR_VAD_MODEL or "<不启用>",
        settings.FUNASR_PUNC_MODEL or "<不启用>",
        spk_model or "<不启用>",
        settings.FUNASR_HUB,
        settings.FUNASR_DEVICE,
        settings.FUNASR_NCPU,
    )
    kwargs: dict[str, Any] = {
        "model": asr_model,
        "hub": settings.FUNASR_HUB,
        "device": settings.FUNASR_DEVICE,
        "ncpu": settings.FUNASR_NCPU,
        # worker 是后台进程，进度条和联网版本检查都只会把日志刷脏
        "disable_pbar": True,
        "disable_update": True,
    }
    if settings.FUNASR_VAD_MODEL:
        kwargs["vad_model"] = settings.FUNASR_VAD_MODEL
        kwargs["vad_kwargs"] = {
            "max_single_segment_time": settings.FUNASR_VAD_MAX_SEGMENT_MS
        }
    if settings.FUNASR_PUNC_MODEL:
        kwargs["punc_model"] = settings.FUNASR_PUNC_MODEL
    if spk_model:
        # 挂上声纹模型后，FunASR 会在 sentence_info 的每一句里带上 spk 编号
        kwargs["spk_model"] = spk_model

    from funasr import AutoModel

    model = AutoModel(**kwargs)
    _models[key] = model
    return model


def format_timestamp(seconds: float) -> str:
    """秒数转 HH:MM:SS。"""
    total = int(seconds)
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def _segment_text(value: Any) -> str:
    """取出一句的文本。

    正常路径下 sentence_info 里的 text 已经是整句字符串；没有标点模型可对齐时
    FunASR 会退化成「按空格切开的字列表」，这里拼回去（中文无需空格分隔）。
    高精度模型带的 <|zh|> 之类富转写标记不属于正文，一并剥掉。
    """
    if isinstance(value, list):
        text = "".join(str(v) for v in value)
    else:
        text = str(value or "")
    return _RICH_TAG_RE.sub("", text).strip()


def _sentence_text(sentence: dict) -> str:
    """取一句的正文，text 和 sentence 两个键都认。

    FunASR 各分支给的键不统一：按标点切句给 text，按 VAD 段切句（模型不产字级
    时间戳、又开了说话人识别时会走到这条路）只给 sentence。只认一个会整篇丢空。
    """
    text = _segment_text(sentence.get("text"))
    return text or _segment_text(sentence.get("sentence"))


def _sentences(result: dict) -> list[dict]:
    """从 generate 的结果里取句子列表。

    带 punc_model 时 `sentence_info` 是「按标点切句 + 起止毫秒」，正合我们的用途；
    模型不产时间戳或对齐失败时它会缺，退化成整段算一句，至少不丢正文。
    """
    info = result.get("sentence_info")
    if isinstance(info, list) and info:
        return info
    text = _segment_text(result.get("text"))
    return [{"text": text, "start": 0, "end": 0}] if text else []


def _speaker_label(value: Any) -> str:
    """把 sentence_info 里的 spk 转成给人看的标签。

    FunASR 给的是从 0 开始的说话人编号，展示时加一更符合直觉；
    没聚类到说话人的句子拿不到 spk，返回空串，正文就不带标签。
    """
    if value is None:
        return ""
    try:
        return f"说话人{int(value) + 1}"
    except (TypeError, ValueError):
        text = str(value).strip()
        return f"说话人{text}" if text else ""


def _to_segments(sentences: list[dict], with_speaker: bool) -> list[TranscriptSegment]:
    """把 FunASR 的句子列表转成统一的片段模型。

    start / end 是相对整段音频的绝对毫秒，向量化后就是检索命中时的播放定位依据，
    所以这里只做取值和兜底，不做任何取整或平移。
    """
    segments: list[TranscriptSegment] = []
    for sentence in sentences:
        text = _sentence_text(sentence)
        if not text:
            continue
        # sentence_info 里的 start / end 是毫秒
        start_ms = int(sentence.get("start") or 0)
        end_ms = int(sentence.get("end") or 0)
        segments.append(
            TranscriptSegment(
                start_ms=start_ms,
                # 个别分支只给 start，兜成起点，别让区间倒挂
                end_ms=max(end_ms, start_ms),
                text=text,
                speaker=_speaker_label(sentence.get("spk")) if with_speaker else "",
            )
        )
    return segments


def format_lines(segments: list[TranscriptSegment]) -> list[str]:
    """把片段拼成 Markdown 正文行：`[时间戳] 说话人：正文`。"""
    lines = []
    for segment in segments:
        stamp = format_timestamp(segment.start_ms / 1000)
        prefix = f"{segment.speaker}：" if segment.speaker else ""
        lines.append(f"[{stamp}] {prefix}{segment.text}")
    return lines


def _generate(wav_path: Path, asr_model: str, spk_model: str) -> dict:
    """跑一次识别。耗时都在这里：VAD 切段 -> ASR 识别 -> 加标点（-> 声纹聚类）。"""
    results = _get_model(asr_model, spk_model).generate(
        input=str(wav_path),
        # 要按标点切出的句级时间戳，正文行首的时间靠它
        sentence_timestamp=True,
    )
    return results[0] if results else {}


def transcribe(
    source_path: Path, options: Optional[AsrOptions] = None, *, input_format: str | None = None
) -> Transcript:
    """转写一个音视频文件，返回（句子片段 + 汇总信息）。

    视频也能直接传进来：抽音轨这一步会把视频流丢掉。
    options 为空时按标准档、不做说话人识别处理。
    """
    opts = options or AsrOptions()
    asr_model = resolve_asr_model(opts.tier)
    spk_model = resolve_spk_model(opts.speaker_id)

    # 转出来的 WAV 只是喂模型的中间产物，不进任务输出目录，用完即删
    with tempfile.TemporaryDirectory(prefix="enjiu_asr_") as tmp_dir:
        wav_path = ffmpeg_tool.extract_audio(source_path, Path(tmp_dir) / "audio.wav", input_format=input_format)
        try:
            result = _generate(wav_path, asr_model, spk_model)
        except Exception:  # noqa: BLE001 - 高级档模型不可用不该让整个导入失败
            if asr_model == settings.FUNASR_MODEL:
                raise
            log.warning(
                "高级档模型 %s 转写失败，回落到标准档 %s：%s",
                asr_model,
                settings.FUNASR_MODEL,
                source_path.name,
                exc_info=True,
            )
            asr_model = settings.FUNASR_MODEL
            # WAV 还在 with 作用域内，回落这次不用重新抽音轨
            result = _generate(wav_path, asr_model, spk_model)

    sentences = _sentences(result)
    segments = _to_segments(sentences, bool(spk_model))

    info = TranscriptInfo(
        duration=max((s.end_ms for s in segments), default=0) / 1000,
        segment_count=len(segments),
        model=asr_model,
        tier_label=opts.tier_label,
        speaker_count=len({s.speaker for s in segments if s.speaker}),
    )
    log.info(
        "语音转写完成：%s 精度=%s 模型=%s 时长=%.1fs 分句=%d 说话人=%s",
        source_path.name,
        info.tier_label,
        info.model,
        info.duration,
        info.segment_count,
        info.speaker_count if spk_model else "<不启用>",
    )
    return Transcript(segments=segments, info=info)


def transcribe_lines(
    source_path: Path, options: Optional[AsrOptions] = None
) -> tuple[list[str], TranscriptInfo]:
    """转写并直接返回（带时间戳的正文行，汇总信息）。"""
    transcript = transcribe(source_path, options)
    return format_lines(transcript.segments), transcript.info


def to_markdown(source_path: Path, transcript: Transcript) -> str:
    """把转写结果渲染成 Markdown 文本。

    正文按识别出的句子逐行输出，行首带起始时间戳，方便回溯原音频位置；
    开了说话人识别时时间戳后面还会带上说话人标签。
    """
    info = transcript.info

    header = [
        f"# 音频转写：{source_path.name}",
        "",
        "| 项目 | 值 |",
        "| --- | --- |",
        f"| 文件 | {source_path.name} |",
        f"| 时长 | {format_timestamp(info.duration)} |",
        f"| 分句数 | {info.segment_count} |",
        f"| 模型 | FunASR {info.model} |",
        f"| ASR 精度 | {info.tier_label} |",
    ]
    if info.speaker_count:
        header.append(f"| 说话人 | 已识别 {info.speaker_count} 人 |")
    header += [
        "",
        "## 转写正文",
        "",
    ]
    body = format_lines(transcript.segments) or ["_未识别到语音内容。_"]
    return "\n".join(header + body) + "\n"
