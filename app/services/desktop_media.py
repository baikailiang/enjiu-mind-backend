"""Validate and extract task-scoped evidence using the existing media processors."""

import logging
import math
from pathlib import Path

log = logging.getLogger(__name__)
MAX_BYTES = 32 * 1024 * 1024
RETENTION_SECONDS = 24 * 60 * 60
FORMATS = {
    ".png": ("image", "image/png"), ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"), ".webp": ("image", "image/webp"),
    ".mp3": ("audio", "audio/mpeg"), ".wav": ("audio", "audio/wav"),
    ".m4a": ("audio", "audio/mp4"), ".mp4": ("video", "video/mp4"),
    ".mov": ("video", "video/quicktime"), ".webm": ("video", "video/webm"),
}


def valid_signature(suffix: str, head: bytes) -> bool:
    riff = head[:4] == b"RIFF"
    if suffix in (".mp4", ".m4a", ".mov"):
        box = head[4:8]
        if box == b"ftyp":
            return True
        return suffix == ".mov" and box in (b"moov", b"wide", b"free", b"mdat") and int.from_bytes(head[:4], "big") >= 8
    if suffix == ".mp3":
        return head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 255 and head[1] & 224 == 224)
    if suffix == ".wav":
        return riff and head[8:12] == b"WAVE"
    if suffix == ".webp":
        return riff and head[8:12] == b"WEBP"
    signatures = {".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff",
                  ".jpeg": b"\xff\xd8\xff", ".webm": b"\x1a\x45\xdf\xa3"}
    return suffix in signatures and head.startswith(signatures[suffix])


INPUT_FORMATS = {
    ".mp3": "mp3", ".wav": "wav", ".mp4": "mov", ".m4a": "mov",
    ".mov": "mov", ".webm": "matroska",
}


class UnreadableMedia(ValueError):
    pass


def analyze(source: Path, work: Path, kind: str, vision, progress):
    from billiard.exceptions import SoftTimeLimitExceeded
    from app.services import vlm_client

    evidence, warnings = [], []
    duration_ms = None
    vendor = getattr(vision, "vendor", "")
    vision_ready = vlm_client.is_configured(vendor, record=vision)

    def add(channel, value, start_ms=None, end_ms=None, speaker=None):
        value = value.strip()
        for offset in range(0, len(value), 2400):
            if len(evidence) == 6000:
                if "证据片段超过处理上限，结果仅覆盖部分内容" not in warnings:
                    warnings.append("证据片段超过处理上限，结果仅覆盖部分内容")
                break
            evidence.append({"kind": channel, "text": value[offset:offset + 2400],
                             "startMs": start_ms, "endMs": end_ms, "speaker": speaker or None})

    if kind == "image":
        from PIL import Image, ImageOps
        from app.services import picture_ocr

        progress(20, "正在读取图片和识别文字")
        normalized = work / "image.jpg"
        try:
            with Image.open(source) as image:
                if image.width * image.height > 24_000_000:
                    raise UnreadableMedia("图片超过 2400 万像素")
                if getattr(image, "n_frames", 1) != 1:
                    raise UnreadableMedia("暂不支持动画图片，请选择一张静态图片")
                image = ImageOps.exif_transpose(image).convert("RGB")
                image.thumbnail((3000, 3000))
                image.save(normalized, quality=94)
        except (OSError, Image.DecompressionBombError) as exc:
            raise UnreadableMedia("图片损坏或像素超过限制") from exc

        try:
            add("ocr", picture_ocr.ocr_image(normalized) or "")
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            log.exception("Desktop media OCR failed")
        if not evidence:
            warnings.append("未提取到可用的图片文字")
        if vision_ready:
            progress(60, "正在理解图片内容")
            try:
                add("visual", vlm_client.describe_frames(
                    [normalized], vendor=vendor, record=vision,
                    prompt="根据这张图片描述可见对象、位置、颜色、关系及图表所表达的信息，如实记录可读文字。信息不清楚时请标明。",
                ))
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                log.exception("Desktop image vision failed")
                warnings.append("图片视觉理解失败")
        else:
            warnings.append("模型中心未配置可用的默认视觉模型")
    else:
        from app.core.config import settings
        from app.services import audio_transcriber, video_processor

        input_format = INPUT_FORMATS[source.suffix.lower()]
        progress(12, "正在检查媒体时长和轨道")
        try:
            info = video_processor.probe(source, input_format=input_format)
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:
            raise UnreadableMedia("媒体容器无法读取，请尝试重新导出") from exc
        max_seconds = 1800 if kind == "video" else 3600
        if not info.duration or not math.isfinite(info.duration) or not 0 < info.duration <= max_seconds:
            raise UnreadableMedia(f"无法确认媒体时长，或时长超过 {max_seconds // 60} 分钟")
        duration_ms = int(info.duration * 1000)
        if (kind == "video" and not info.has_video) or (kind == "audio" and not info.has_audio):
            raise UnreadableMedia("文件中缺少对应的音频或视频轨道")

        if info.has_audio:
            progress(25, "正在转写语音")
            try:
                transcript = audio_transcriber.transcribe(source, input_format=input_format)
                for segment in transcript.segments:
                    add("speech", segment.text, segment.start_ms, segment.end_ms, segment.speaker)
                if not evidence:
                    warnings.append("未识别到可用语音")
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                log.exception("Desktop media transcription failed")
                warnings.append("语音转写失败")
        elif kind == "video":
            warnings.append("视频没有音轨")

        if kind == "video" and vision_ready:
            progress(55, "正在抽取视频帧")
            interval = max(2, math.ceil(info.duration / max(1, min(180, settings.VIDEO_FRAME_MAX_COUNT or 180))))
            try:
                frames = video_processor.extract_frames(source, work / "frames", interval, input_format=input_format)
                progress(70, "正在按时间段理解视频画面")
                window_sec = max(20, math.ceil(info.duration / max(1, min(30, settings.VLM_MAX_CALLS_PER_VIDEO or 1))))
                shots, notes = video_processor.understand_frames(
                    frames, interval=interval, window_sec=window_sec, vendor=vendor,
                    duration_ms=duration_ms, record=vision,
                )
                for shot in shots:
                    add("visual", shot.text, shot.start_ms, shot.end_ms)
                if not shots:
                    warnings.append("未提取到可用画面")
                elif notes or shots[-1].end_ms < duration_ms - window_sec * 1000:
                    warnings.append("视频视觉分析仅覆盖部分时间段")
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                log.exception("Desktop video vision failed")
                warnings.append("视频画面理解失败")
        elif kind == "video":
            warnings.append("模型中心未配置可用的默认视觉模型")

    if not evidence:
        raise UnreadableMedia("；".join(warnings) or "未识别到可用内容")
    return {"durationMs": duration_ms, "evidence": evidence, "warnings": warnings,
            "coverage": sorted({item["kind"] for item in evidence})}
