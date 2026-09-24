"""
视频导入：语音转文字 +（深度模式）FFmpeg 间隔抽帧与画面理解。

两种模式，由前端向导传下来的 config 决定（解析策略 -> 视频导入模式；
采样率在媒体处理里，选了深度模式才出现）：

- 极速模式 `fast`（纯文案）：只把音轨转成带时间戳的文字。
- 深度模式 `deep`（文案 + 画面）：在此之上按采样率抽帧，把帧按时间窗口交给
  厂商的在线多模态模型描述成文字。画面描述连同转写文案一起走 bge-m3 向量化
  （见 `video_indexer`），检索命中后用记录上的 start_ms 定位播放点；
  抽出的帧还会按时间点列进 Markdown 的关键帧清单。

深度模式下厂商没配齐时会退化成「只抽帧、不理解画面」，并在 Markdown 里留一条
提示——不因为少配一个密钥就让整个导入任务失败。

只在 worker 进程里被 import（经 `document_parser.parse_document` 的视频分支）。
探测容器信息用 PyAV，抽帧用 FFmpeg 命令行：`fps` 滤镜处理变帧率和 B 帧
比自己算 PTS 靠得住，长视频的内存占用也稳定。
"""
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import av

from app.core.config import settings
from app.services import audio_transcriber, ffmpeg_tool, transcript_chunker, vlm_client
from app.services.transcript import TranscriptSegment, VisualShot

log = logging.getLogger(__name__)

# 导入模式标识，与前端 advanced.videoMode 的取值一致
VIDEO_MODE_FAST = "fast"
VIDEO_MODE_DEEP = "deep"
VIDEO_MODE_LABELS = {
    VIDEO_MODE_FAST: "极速模式（纯文案）",
    VIDEO_MODE_DEEP: "深度模式（文案 + 画面）",
}

# 抽出来的帧统一放在输出目录的这个子目录下，Markdown 用相对路径引用
FRAME_DIR_NAME = "frames"


@dataclass
class VideoInfo:
    """容器层面的基础信息，用于决定能不能转写 / 能不能抽帧。"""

    duration: Optional[float]
    has_audio: bool
    has_video: bool


@dataclass(frozen=True)
class VideoOptions:
    """一次视频导入的可调项，全部来自导入向导。"""

    # 导入模式：fast 纯文案 / deep 文案 + 画面
    mode: str = VIDEO_MODE_FAST
    # 抽帧间隔（秒），只有深度模式用得上
    frame_interval: int = 2
    # 画面理解用哪家厂商的在线 API
    vlm_vendor: str = ""
    # 画面理解用该厂商下的哪个模型；空串表示用服务端为该厂商配置的模型
    vlm_model: str = ""
    # 画面描述按多少秒一个窗口聚合，复用向导的时间轴分块间隔，
    # 这样画面块与文案块的时间粒度是一致的
    window_sec: int = 30

    @property
    def visual(self) -> bool:
        """要不要做画面理解。深度模式就是「文案 + 画面」，两者是同一件事。"""
        return self.mode == VIDEO_MODE_DEEP

    @property
    def needs_frames(self) -> bool:
        """要不要抽帧。画面理解得有帧可看，关键帧清单也来自这些帧。"""
        return self.visual


@dataclass
class VideoResult:
    markdown: str
    frame_paths: list[Path]
    # 语音转写出的句子片段（带绝对起止毫秒），上层拿它做向量化
    transcript_segments: list[TranscriptSegment] = field(default_factory=list)
    # 画面描述（开了画面理解才有），同样带绝对起止毫秒
    visual_shots: list[VisualShot] = field(default_factory=list)


def normalize_mode(value: object) -> str:
    """把前端传来的模式值归一化，认不出的一律当极速模式。"""
    return VIDEO_MODE_DEEP if str(value).strip().lower() == VIDEO_MODE_DEEP else VIDEO_MODE_FAST


def options_from_config(config: dict) -> VideoOptions:
    """从向导传下来的 config 里取出视频的全部可调项。

    前端把整份表单 JSON 化后塞进 config，视频这几项挂在 advanced 下；
    这里也认平铺写法，两处都取不到就退回 settings 里的默认值。
    """
    raw_advanced = config.get("advanced")
    advanced = raw_advanced if isinstance(raw_advanced, dict) else {}

    def pick(name: str) -> object:
        return advanced.get(name, config.get(name))

    raw_interval = pick("videoSampleRate")
    try:
        interval = int(raw_interval)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        interval = settings.VIDEO_FRAME_INTERVAL
    if interval < 1:
        interval = settings.VIDEO_FRAME_INTERVAL

    return VideoOptions(
        mode=normalize_mode(pick("videoMode")),
        frame_interval=interval,
        vlm_vendor=vlm_client.normalize_vendor(pick("vlmVendor")),
        vlm_model=vlm_client.normalize_model(pick("vlmModel")),
        # 画面窗口跟着文案分块的时间间隔走
        window_sec=transcript_chunker.options_from_config(config)[0],
    )


def probe(source_path: Path) -> VideoInfo:
    """读容器信息。文件损坏或不是媒体文件时抛异常，由上层落到任务失败原因里。"""
    with av.open(str(source_path)) as container:
        duration = (
            container.duration / av.time_base if container.duration is not None else None
        )
        return VideoInfo(
            duration=duration,
            has_audio=bool(container.streams.audio),
            has_video=bool(container.streams.video),
        )


def _frame_filter(interval: int) -> str:
    """拼 -vf 表达式：每 interval 秒一帧，再按需缩宽。

    scale 里的 min(...) 有逗号，而 ffmpeg 用逗号分隔滤镜，必须转义成 `\\,`。
    只缩不放：源本来就比目标窄时保持原样，避免插值出一堆糊图。
    """
    parts = [f"fps=1/{interval}"]
    width = settings.VIDEO_FRAME_WIDTH
    if width > 0:
        parts.append(f"scale=w=min({width}\\,iw):h=-2")
    return ",".join(parts)


def extract_frames(source_path: Path, frame_dir: Path, interval: int) -> list[Path]:
    """用 FFmpeg 每 interval 秒抽一帧存成 JPEG，返回按时间顺序排好的路径。"""
    frame_dir.mkdir(parents=True, exist_ok=True)
    log.info(
        "开始抽帧：%s 间隔=%ss 上限=%s 帧",
        source_path.name,
        interval,
        settings.VIDEO_FRAME_MAX_COUNT,
    )
    ffmpeg_tool.run(
        [
            "-i",
            str(source_path),
            "-vf",
            _frame_filter(interval),
            # 帧数上限，兜住长视频把磁盘写满
            "-frames:v",
            str(settings.VIDEO_FRAME_MAX_COUNT),
            "-q:v",
            "3",
            str(frame_dir / "frame_%05d.jpg"),
        ],
        what="抽帧",
    )

    frames = sorted(frame_dir.glob("frame_*.jpg"))
    log.info("抽帧完成：%s 共 %d 帧", source_path.name, len(frames))
    return frames


def _frame_table(frames: list[Path], interval: int) -> list[str]:
    """关键帧清单。图片用相对路径引用，让 Markdown 连同目录一起搬走也不断链。

    `fps=1/interval` 是从 0 秒开始每隔 interval 秒出一帧，所以第 i 帧（从 1 计）
    对应 (i-1)*interval 秒。
    """
    rows = ["| 时间点 | 画面 |", "| --- | --- |"]
    for index, frame in enumerate(frames):
        stamp = audio_transcriber.format_timestamp(index * interval)
        rows.append(f"| {stamp} | ![{frame.stem}]({FRAME_DIR_NAME}/{frame.name}) |")
    return rows


def _frame_time_ms(index: int, interval: int) -> int:
    """第 index 帧（从 0 计）对应的绝对毫秒。

    与 `_frame_table` 同一个算法：`fps=1/interval` 从 0 秒起每隔 interval 秒出一帧。
    这个时间一路传到 Milvus 的 start_ms，就是检索命中画面后要跳过去的播放点。
    """
    return index * interval * 1000


def _pick_frames(frames: list[Path], limit: int) -> list[Path]:
    """窗口里帧太多时均匀取样。

    一次多图请求带的图越多越贵，也越容易撞上厂商的图片数或 token 上限；
    均匀取样比只取前几张更能覆盖这个窗口里的画面变化。
    """
    if limit <= 0 or len(frames) <= limit:
        return frames
    if limit == 1:
        return [frames[0]]
    step = (len(frames) - 1) / (limit - 1)
    return [frames[round(i * step)] for i in range(limit)]


def understand_frames(
    frames: list[Path],
    *,
    interval: int,
    window_sec: int,
    vendor: str,
    model: str = "",
    duration_ms: Optional[int] = None,
    record: object = None,
) -> tuple[list[VisualShot], list[str]]:
    """把帧按时间窗口交给厂商的多模态模型，产出每个窗口的画面描述。

    model 是向导选的模型名；record 是模型中心登记的那条视觉模型记录——给了它就优先
    用记录里的接口地址与密钥，没给才回落服务端 `VLM_<厂商>_*` 配置。

    返回（画面描述列表，给 Markdown 的提示信息）。窗口取自向导的时间轴分块间隔，
    这样画面块与文案块的时间粒度一致，检索结果不会一边粗一边细。

    单个窗口失败只跳过它并记日志——公网接口抖一下很常见，不该因此废掉整个视频；
    但所有窗口都失败就抛异常，那通常是密钥或模型配的不对，
    不该产出一个「看起来成功、其实没有画面」的任务。
    """
    if not frames:
        return [], []

    window_ms = max(1, window_sec) * 1000
    groups: dict[int, list[tuple[int, Path]]] = {}
    for index, frame in enumerate(frames):
        start_ms = _frame_time_ms(index, interval)
        groups.setdefault(start_ms // window_ms, []).append((start_ms, frame))

    max_calls = max(1, settings.VLM_MAX_CALLS_PER_VIDEO)
    shots: list[VisualShot] = []
    notes: list[str] = []
    failures = 0
    calls = 0

    for _, items in sorted(groups.items()):
        if calls >= max_calls:
            notes.append(
                f"画面理解已达单个视频的调用上限 {max_calls} 次，后面的画面没有描述；"
                f"可调大 VLM_MAX_CALLS_PER_VIDEO 或放宽抽帧间隔。"
            )
            break

        picked = _pick_frames([f for _, f in items], settings.VLM_MAX_FRAMES_PER_CALL)
        calls += 1
        try:
            text = vlm_client.describe_frames(picked, vendor=vendor, model=model, record=record)
        except RuntimeError:
            failures += 1
            log.warning(
                "画面理解失败，已跳过该窗口：起点=%sms 帧数=%d",
                items[0][0],
                len(picked),
                exc_info=True,
            )
            continue

        # 一帧代表它之后的 interval 秒，所以窗口末尾取最后一帧再往后一个间隔
        end_ms = items[-1][0] + interval * 1000
        if duration_ms:
            end_ms = min(end_ms, duration_ms)
        shots.append(
            VisualShot(
                start_ms=items[0][0],
                end_ms=max(end_ms, items[0][0]),
                text=text,
                frame_count=len(picked),
            )
        )

    if failures and not shots:
        raise RuntimeError(
            f"画面理解全部失败（{failures} 个时间窗口），请检查多模态厂商的密钥、模型与网络"
        )
    if failures:
        notes.append(f"有 {failures} 个时间窗口的画面理解失败，已跳过这些画面。")

    log.info(
        "画面理解完成：窗口=%d 成功=%d 失败=%d 调用=%d 厂商=%s",
        len(groups),
        len(shots),
        failures,
        calls,
        vendor,
    )
    return shots, notes


def _visual_table(shots: list[VisualShot]) -> list[str]:
    """画面描述清单，按时间点排。表格里的时间点就是入库的 start_ms。"""
    rows = ["| 时间点 | 画面描述 |", "| --- | --- |"]
    for shot in shots:
        stamp = audio_transcriber.format_timestamp(shot.start_ms / 1000)
        # 表格里不能出现裸换行，描述里的换行统一压成空格
        text = " ".join(shot.text.split())
        rows.append(f"| {stamp} | {text} |")
    return rows


def process_video(
    source_path: Path,
    output_dir: Path,
    *,
    options: Optional[VideoOptions] = None,
    asr_options: Optional[audio_transcriber.AsrOptions] = None,
    progress: Optional[Callable[[str, int, str], None]] = None,
    vlm_record: object = None,
) -> VideoResult:
    """按指定选项处理一个视频，返回 Markdown、关键帧、转写片段与画面描述。

    asr_options 是向导「媒体处理」里的 ASR 精度与说话人识别，原样转给语音转写。
    vlm_record 是模型中心登记的那条视觉模型记录（用户在模型中心填的接口地址与密钥，
    调用时就用它，不用去配 .env）。
    转写片段与画面描述都带绝对起止毫秒，上层用它们做向量化（见 `video_indexer`）。
    """
    opts = options or VideoOptions()
    mode = normalize_mode(opts.mode)
    interval = max(1, int(opts.frame_interval))
    info = probe(source_path)

    if not info.has_audio and mode == VIDEO_MODE_FAST:
        raise RuntimeError(
            "视频没有音轨，极速模式提取不到任何文案；请改用深度模式（文案 + 画面）"
        )

    notes: list[str] = []

    lines: list[str] = []
    segments: list[TranscriptSegment] = []
    asr_info = None
    if info.has_audio:
        if progress:
            progress("transcribing", 20, "正在进行语音转写")
        transcript = audio_transcriber.transcribe(source_path, asr_options)
        segments = transcript.segments
        asr_info = transcript.info
        lines = audio_transcriber.format_lines(segments)
    else:
        notes.append("视频没有音轨，已跳过语音转写。")

    # 深度模式才抽帧：帧既是画面理解的输入，也是 Markdown 里的关键帧清单
    frames: list[Path] = []
    if opts.needs_frames:
        if info.has_video:
            if progress:
                progress("extracting_frames", 30, "正在提取视频帧")
            frames = extract_frames(source_path, output_dir / FRAME_DIR_NAME, interval)
            if len(frames) >= settings.VIDEO_FRAME_MAX_COUNT:
                notes.append(
                    f"已达抽帧上限 {settings.VIDEO_FRAME_MAX_COUNT} 帧，"
                    f"视频后半段未抽取；可调大 VIDEO_FRAME_MAX_COUNT 或放宽抽帧间隔。"
                )
        else:
            notes.append("文件里没有视频流，已跳过抽帧。")

    shots: list[VisualShot] = []
    if opts.visual:
        if progress and frames:
            progress("understanding_images", 40, "正在理解视频画面")
        if not frames:
            notes.append("没有抽到画面，已跳过画面理解。")
        elif not vlm_client.is_configured(opts.vlm_vendor, model=opts.vlm_model, record=vlm_record):
            config = vlm_client.resolve_vendor(opts.vlm_vendor, model=opts.vlm_model, record=vlm_record)
            notes.append(
                f"模型中心里没有可用的 {config.label} 视觉模型"
                f"（缺 {'、'.join(vlm_client.missing_settings(config))}），"
                f"已跳过画面理解；请在「模型中心 → 视觉理解」登记该厂商的模型并填写 API Key。"
            )
            log.warning(
                "深度模式要做画面理解但厂商未配齐，只抽帧不理解：厂商=%s", config.key
            )
        else:
            duration_ms = int(info.duration * 1000) if info.duration else None
            shots, visual_notes = understand_frames(
                frames,
                interval=interval,
                window_sec=opts.window_sec,
                vendor=opts.vlm_vendor,
                model=opts.vlm_model,
                duration_ms=duration_ms,
                record=vlm_record,
            )
            notes += visual_notes

    duration = info.duration if info.duration is not None else (
        asr_info.duration if asr_info else None
    )

    meta = [
        "| 项目 | 值 |",
        "| --- | --- |",
        f"| 文件 | {source_path.name} |",
        f"| 导入模式 | {VIDEO_MODE_LABELS[mode]} |",
    ]
    if duration is not None:
        meta.append(f"| 时长 | {audio_transcriber.format_timestamp(duration)} |")
    if asr_info is not None:
        meta.append(f"| 分句数 | {asr_info.segment_count} |")
        meta.append(f"| 语音模型 | FunASR {asr_info.model} |")
        meta.append(f"| ASR 精度 | {asr_info.tier_label} |")
        if asr_info.speaker_count:
            meta.append(f"| 说话人 | 已识别 {asr_info.speaker_count} 人 |")
    if opts.needs_frames:
        meta.append(f"| 抽帧间隔 | 每 {interval} 秒一帧 |")
        meta.append(f"| 关键帧数 | {len(frames)} |")
    if opts.visual:
        vendor = vlm_client.resolve_vendor(opts.vlm_vendor, model=opts.vlm_model, record=vlm_record)
        meta.append(f"| 画面理解 | {vendor.label} {vendor.model or '<未配置模型>'} |")
        meta.append(f"| 画面描述段数 | {len(shots)} |")

    parts = [f"# 视频导入：{source_path.name}", "", *meta, ""]
    if notes:
        parts += [f"> {note}" for note in notes] + [""]

    parts += ["## 语音转写", ""]
    parts += lines or ["_未识别到语音内容。_"]

    if shots:
        parts += ["", "## 画面描述", "", *_visual_table(shots)]

    # 帧只有深度模式才会有，所以这里不用再判模式
    if frames:
        parts += ["", "## 关键帧", "", *_frame_table(frames, interval)]

    log.info(
        "视频处理完成：%s 模式=%s 转写行数=%d 关键帧=%d 画面描述=%d",
        source_path.name,
        mode,
        len(lines),
        len(frames),
        len(shots),
    )
    return VideoResult(
        markdown="\n".join(parts) + "\n",
        frame_paths=frames,
        transcript_segments=segments,
        visual_shots=shots,
    )
