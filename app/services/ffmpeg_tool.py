"""
FFmpeg 命令行封装：定位可执行文件、抽音轨、抽帧的公共部分。

音频转写（`audio_transcriber`）和视频处理（`video_processor`）都要用 FFmpeg：
前者把任意容器统一转成 16kHz 单声道 WAV 再喂给 FunASR，后者还要间隔抽帧。
定位逻辑只写一份，避免两边跑偏。
"""
import logging
import shutil
import subprocess
from pathlib import Path

from app.core.config import settings

log = logging.getLogger(__name__)

# FunASR 声学模型的输入采样率，转音轨时固定按它重采样
ASR_SAMPLE_RATE = 16000


def resolve_ffmpeg() -> str:
    """定位 ffmpeg 可执行文件。

    优先级：显式配置的 FFMPEG_BINARY > PATH 上的 ffmpeg > imageio-ffmpeg 自带的
    静态二进制。最后这一档让服务器不装 ffmpeg 也能跑，同时运维想换成自己编的
    版本时只改一个配置项。
    """
    configured = settings.FFMPEG_BINARY.strip()
    if configured:
        return configured

    found = shutil.which("ffmpeg")
    if found:
        return found

    try:
        import imageio_ffmpeg
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给一句能照着做的提示
        raise RuntimeError(
            "找不到 ffmpeg：PATH 上没有，也没装 imageio-ffmpeg。"
            "请安装 ffmpeg 或 pip install imageio-ffmpeg，或用 FFMPEG_BINARY 指定路径"
        ) from exc
    return imageio_ffmpeg.get_ffmpeg_exe()


def run(args: list[str], *, what: str) -> None:
    """跑一条 ffmpeg 命令，失败时把 stderr 摘要抛出去。

    stderr 会落到任务的 error_message 里，所以只截前 500 字，
    避免一屏 ffmpeg 日志把失败原因冲掉。
    """
    command = [resolve_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", *args]
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=settings.FFMPEG_TIMEOUT,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"FFmpeg {what}失败（退出码 {completed.returncode}）："
            f"{completed.stderr.strip()[:500]}"
        )


def input_args(path: Path, input_format: str | None = None) -> list[str]:
    options = ["-protocol_whitelist", "file,pipe", "-f", input_format] if input_format else []
    return [*options, "-i", str(path)]


def extract_audio(source_path: Path, wav_path: Path, *, input_format: str | None = None) -> Path:
    """把任意音视频容器的音轨转成 16kHz 单声道 WAV。

    FunASR 自己也能读 mp3 / m4a 这些容器，但它的读取是三级兜底（见 funasr
    utils/load_utils.py）：先 torchaudio.load，失败转 soundfile，再失败才调
    ffmpeg——而最后那一级要求 ffmpeg 在 PATH 上，本项目刻意不做这个要求
    （见 resolve_ffmpeg，允许回落到 imageio-ffmpeg 自带的静态二进制）。
    而且那两层兜底都是裸 except，真正的失败原因会被吞掉。
    统一先过一遍 FFmpeg：输入格式不再是变量，失败点只有一个且错误信息可读。
    """
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    run(
        [
            *input_args(source_path, input_format),
            # 只要音频流，丢掉视频和字幕
            "-vn",
            "-sn",
            "-ac",
            "1",
            "-ar",
            str(ASR_SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(wav_path),
        ],
        what="抽取音轨",
    )
    log.info(
        "音轨已转成 %dHz 单声道 WAV：%s（%.1f MB）",
        ASR_SAMPLE_RATE,
        source_path.name,
        wav_path.stat().st_size / 1024 / 1024,
    )
    return wav_path
