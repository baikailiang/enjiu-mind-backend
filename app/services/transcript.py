"""
转写数据模型：句子片段与时间轴分块。

刻意只依赖标准库：`document_parser` / `import_task_service` 这些不碰 funasr 的模块
也要拿它做类型，放在这里就不会把 ASR 的重依赖带进 API 进程。

一条 `TranscriptSegment` 就是 ASR 的一句（或一个 VAD 段），带绝对起止毫秒；
向量检索要「从相关时间点开播」，靠的就是这两个数一路传到 Milvus 的字段里。
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class TranscriptSegment:
    """转写出的一句，时间是相对整段音频的绝对毫秒。"""

    start_ms: int
    end_ms: int
    text: str
    # 说话人标签（如「说话人1」）；没开说话人识别时为空串
    speaker: str = ""


@dataclass(frozen=True)
class TimelineChunk:
    """按时间轴切出的一块，就是向量库里的一条记录。"""

    # 在本文件内的序号，从 0 开始
    index: int
    # 播放定位用的起止毫秒：start_ms 就是前端应该跳过去的播放点
    start_ms: int
    end_ms: int
    # 送去做向量化的正文
    text: str
    # 这一块里出现过的说话人标签，按首次出现排序
    speakers: tuple[str, ...] = ()


@dataclass(frozen=True)
class VisualShot:
    """一个时间窗口的画面描述（视频开了画面理解才有）。

    多模态模型看的是这个窗口里抽出的若干帧，产出一段描述文字；
    这段文字和转写文案一样要走 bge-m3 向量化，所以时间也必须是绝对毫秒——
    检索命中一条画面描述后，start_ms 就是播放器该跳过去的位置。

    放在这里和 `TranscriptSegment` 做邻居，是为了让 `document_parser`
    这些不碰 av / funasr 的模块也能拿它做类型标注。
    """

    start_ms: int
    end_ms: int
    text: str
    # 这段描述看了几帧，只用于日志与 Markdown 展示
    frame_count: int = 0
