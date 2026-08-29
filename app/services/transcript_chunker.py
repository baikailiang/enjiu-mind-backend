"""
转写文本的时间轴分块：把 ASR 句子按「每 N 秒一块、相邻块重叠 M 秒」聚成块。

音视频在导入向导里被强制走 `chunkStrategy=timeline`（见前端 step-indexing），
参数就是那两个输入框：时间间隔 timeInterval、重叠时间 overlapTime。

为什么按时间而不是按字数：检索命中后要跳到音频的对应位置播放，块的边界必须是
时间边界，块里带的 start_ms 才能直接当播放点用。重叠是为了别让一句话被切在
两块中间导致语义断裂，检索召回时两块都能命中。
"""
import logging

from app.core.config import settings
from app.services.transcript import TimelineChunk, TranscriptSegment

log = logging.getLogger(__name__)


def options_from_config(config: dict) -> tuple[int, int]:
    """从向导传下来的 config 里取出（时间间隔秒，重叠秒）。

    前端把整份表单 JSON 化后塞进 config，这两项是平铺的（timeInterval /
    overlapTime）；取不到或不是数字就退回 settings 里的默认值。
    """
    interval = _positive_int(
        config.get("timeInterval"), settings.AUDIO_CHUNK_INTERVAL_SEC
    )
    overlap = _positive_int(config.get("overlapTime"), settings.AUDIO_CHUNK_OVERLAP_SEC)
    # 重叠必须小于间隔，否则窗口永远推不动
    if overlap >= interval:
        log.warning(
            "重叠时间 %ss 不小于时间间隔 %ss，按 %ss 处理", overlap, interval, interval - 1
        )
        overlap = interval - 1
    return interval, overlap


def _positive_int(value: object, default: int) -> int:
    """把配置值转成正整数，脏数据回落到默认值。"""
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _join_texts(texts: list[str]) -> str:
    """拼接相邻句子。中文之间不加空格，其余情况补一个空格。

    与 FunASR 自己拼长文本的做法一致：中文加空格会在向量化时引入噪声，
    英文不加空格又会把两个词粘成一个。
    """
    cleaned = [t.strip() for t in texts if t and t.strip()]
    if not cleaned:
        return ""
    joined = cleaned[0]
    for text in cleaned[1:]:
        separator = "" if _is_cjk(joined[-1]) and _is_cjk(text[0]) else " "
        joined += separator + text
    return joined


def _is_cjk(char: str) -> bool:
    """粗判一个字符是不是中日韩文字或全角标点。"""
    return "　" <= char <= "鿿" or "＀" <= char <= "￯"


def _build_chunk(index: int, segments: list[TranscriptSegment]) -> TimelineChunk:
    """把一个窗口里的句子拼成一块。

    开了说话人识别时按说话人分行（连续同一人的句子并成一行），
    检索出来的正文能直接看出是谁在说；没开时就是一段连排的正文。
    """
    speakers: list[str] = []
    lines: list[str] = []
    buffer: list[str] = []
    current = ""

    def flush() -> None:
        if not buffer:
            return
        body = _join_texts(buffer)
        lines.append(f"{current}：{body}" if current else body)
        buffer.clear()

    for segment in segments:
        if segment.speaker != current:
            flush()
            current = segment.speaker
        if current and current not in speakers:
            speakers.append(current)
        buffer.append(segment.text)
    flush()

    return TimelineChunk(
        index=index,
        start_ms=min(s.start_ms for s in segments),
        end_ms=max(s.end_ms for s in segments),
        text="\n".join(lines),
        speakers=tuple(speakers),
    )


def chunk_by_timeline(
    segments: list[TranscriptSegment],
    *,
    interval_sec: int,
    overlap_sec: int,
    max_chars: int = 0,
) -> list[TimelineChunk]:
    """把句子按时间窗口聚成块，相邻块重叠 overlap_sec 秒。

    窗口以「窗口内第一句的起始时间」为原点，往后收 interval_sec 秒内开始的句子；
    max_chars > 0 时再加一道字数闸门，防止一段密集语音把块撑得太长（bge-m3 能吃
    8k token，但块越长检索定位越糊）。单句本身超限也至少独占一块，保证不丢正文。
    """
    if not segments:
        return []

    interval_ms = max(1, interval_sec) * 1000
    overlap_ms = max(0, min(overlap_sec, interval_sec - 1)) * 1000
    total = len(segments)

    chunks: list[TimelineChunk] = []
    start_index = 0
    while start_index < total:
        window_start = segments[start_index].start_ms
        window_limit = window_start + interval_ms
        end_index = start_index
        chars = 0
        while end_index < total:
            segment = segments[end_index]
            over_time = segment.start_ms >= window_limit
            over_chars = max_chars > 0 and chars + len(segment.text) > max_chars
            # 窗口里的第一句无论多长都要收进来，否则一句超限就会空转
            if end_index > start_index and (over_time or over_chars):
                break
            chars += len(segment.text)
            end_index += 1

        picked = segments[start_index:end_index]
        chunks.append(_build_chunk(len(chunks), picked))
        if end_index >= total:
            break

        # 下一个窗口从「落在本块末尾这 overlap 秒里」的第一句开始，
        # 同时至少前进一句：否则重叠算出来的起点可能原地不动，死循环。
        # 判据用句子的结束时间而不是开始时间：ct-punc 切出的句子动辄十几秒，
        # 一句横跨边界（开始早于重叠区、结束落在重叠区内）时按开始时间会一句都选不中，
        # 重叠就悄悄退化成 0，跨块的那句话反而被切断
        next_start_ms = picked[-1].end_ms - overlap_ms
        next_index = end_index
        for index in range(start_index + 1, end_index):
            if segments[index].end_ms > next_start_ms:
                next_index = index
                break
        start_index = max(next_index, start_index + 1)

    log.info(
        "时间轴分块完成：句子=%d 块=%d 间隔=%ss 重叠=%ss",
        total,
        len(chunks),
        interval_sec,
        overlap_sec,
    )
    return chunks
