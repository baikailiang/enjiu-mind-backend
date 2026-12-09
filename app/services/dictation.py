"""桌面端语音输入（听写）：校验一小段录音，复用现有 ASR 转成纯文本。

和 `desktop_media` 的区别：那边是任务附件，`.webm` 会按视频处理，结果要落库、
要留证据片段；听写只发生在任务发送前，输入是一段刚录好的短音频，输出只要一段
文本。所以这里单独校验容器（按实际文件头判断，不信扩展名）并按音频解码，
不产生任何业务记录。

ASR 模型很重，`audio_transcriber` 只在真正转写时才 import；同一进程里同时
只允许一个听写任务占用模型，排不上队的请求直接让桌面端稍后重试。
"""

from __future__ import annotations

import logging
import tempfile
import threading
import wave
from pathlib import Path

from app.services import ffmpeg_tool

log = logging.getLogger(__name__)

# 一段听写录音的上限：8 MB 足够 2 分钟 opus，超过就该分段录
MAX_BYTES = 8 * 1024 * 1024
# 单段录音最长 120 秒；桌面端也在同一阈值自动停止
MAX_SECONDS = 120.0
# 太短的录音多半是误触，直接让用户重录，不白跑一次模型
MIN_SECONDS = 0.3
# 等模型空出来的时间；超时按「服务正忙」返回，避免请求堆在 API 进程里
SLOT_WAIT_SECONDS = 10.0

# 容器头 -> (ffmpeg 解复用器, 临时文件后缀)
_AUDIO_FORMATS = {
    "webm": ("matroska", ".webm"),
    "ogg": ("ogg", ".ogg"),
    "mp4": ("mov", ".m4a"),
    "wav": ("wav", ".wav"),
    "mp3": ("mp3", ".mp3"),
}

# 同一进程内串行使用 ASR：模型常驻内存，并发转写只会互相拖慢
_slots = threading.BoundedSemaphore(1)


class DictationRejected(Exception):
    """一段录音不能转写，message 直接回给桌面端展示。"""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


def sniff_audio(head: bytes) -> tuple[str, str] | None:
    """按实际容器头判断录音格式，返回（解复用器，后缀）。

    桌面端 `MediaRecorder` 优先录 `audio/webm;codecs=opus`，但浏览器也可能
    回落成 ogg / mp4；文件名是桌面端自己编的，不能作为解码依据。
    """
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return _AUDIO_FORMATS["webm"]
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return _AUDIO_FORMATS["wav"]
    if head[:4] == b"OggS":
        return _AUDIO_FORMATS["ogg"]
    if head[4:8] == b"ftyp":
        return _AUDIO_FORMATS["mp4"]
    if head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return _AUDIO_FORMATS["mp3"]
    return None


def join_text(transcript) -> str:
    """把句级转写拼成一段纯文本。

    中文句子自带标点，直接相连即可；相邻两句都是英文单词时补一个空格，
    免得粘成一个词。
    """
    parts = [str(getattr(segment, "text", "") or "").strip() for segment in transcript.segments or []]
    text = ""
    for part in (item for item in parts if item):
        if text and text[-1].isascii() and text[-1].isalnum() and part[0].isascii() and part[0].isalnum():
            text += " "
        text += part
    return text


def decoded_seconds(wav_path: Path) -> float:
    """读解码后 WAV 的帧数算时长，不依赖容器元信息。"""
    with wave.open(str(wav_path)) as reader:
        return reader.getnframes() / float(reader.getframerate() or 1)


def transcribe_short(source: Path, *, input_format: str) -> str:
    """校验并转写一段短录音，返回纯文本；不合格时抛 `DictationRejected`。"""
    with tempfile.TemporaryDirectory(prefix="dictation_check_") as work:
        try:
            # 先按音频解码一遍：格式对不对以解码结果为准，也能拿到真实时长
            decoded = ffmpeg_tool.extract_audio(
                source, Path(work) / "audio.wav", input_format=input_format
            )
        except Exception as exc:  # noqa: BLE001 - 解不出来就是录音坏了或不是音频
            log.info("桌面听写录音无法读取：%s", exc)
            raise DictationRejected("录音无法读取，请重新录制", 415) from exc
        try:
            duration = decoded_seconds(decoded)
        except (wave.Error, OSError) as exc:
            raise DictationRejected("录音无法读取，请重新录制", 415) from exc
    if duration < MIN_SECONDS:
        raise DictationRejected("录音太短，请重新录制", 422)
    if duration > MAX_SECONDS + 0.5:
        raise DictationRejected(f"录音超过 {int(MAX_SECONDS)} 秒，请分段录制", 413)

    if not _slots.acquire(timeout=SLOT_WAIT_SECONDS):
        raise DictationRejected("语音识别服务正忙，请稍后重试", 503)
    try:
        from app.services import audio_transcriber

        transcript = audio_transcriber.transcribe(source, input_format=input_format)
    except Exception as exc:  # noqa: BLE001 - 模型/解码失败统一回一句可重试的提示
        log.exception("桌面听写转写失败")
        raise DictationRejected("语音识别失败，请稍后重试", 503) from exc
    finally:
        _slots.release()

    text = join_text(transcript)
    if not text:
        raise DictationRejected("未识别到语音内容", 422)
    log.info("桌面听写完成：时长=%.1fs 字数=%d", duration, len(text))
    return text
