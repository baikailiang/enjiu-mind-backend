"""桌面端语音输入：把一段刚录好的短音频转成纯文本，不落库、不生成草稿。"""

import logging
import os
import tempfile
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool

from app.api.deps import PermissionDep
from app.services import dictation

router = APIRouter(prefix="/desktop-dictation", tags=["桌面语音输入"])
log = logging.getLogger(__name__)


def _transcribe_bytes(payload: bytes, demuxer: str, suffix: str) -> str:
    """写入临时文件 → 校验并转写 → 删除临时文件。

    放在线程池里跑：FFmpeg 和 ASR 都是阻塞操作，不能占住事件循环。
    """
    handle, name = tempfile.mkstemp(prefix="dictation_", suffix=suffix)
    os.close(handle)
    path = Path(name)
    try:
        path.write_bytes(payload)
        return dictation.transcribe_short(path, input_format=demuxer)
    finally:
        path.unlink(missing_ok=True)


@router.post("/transcribe", summary="短录音听写")
async def transcribe(request: Request, ctx: PermissionDep) -> dict[str, str]:
    """接收一段桌面端录音，复用现有 ASR 转写，只返回纯文本。

    录音只作为临时文件存在，转写结束立即删除；调用方（桌面主进程）负责
    在登录会话失效或用户取消时断开请求。
    """
    payload = bytearray()
    async for block in request.stream():
        payload.extend(block)
        if len(payload) > dictation.MAX_BYTES:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "录音超过 8 MB，请分段录制")
    if not payload:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "录音为空，请重新录制")
    selected = dictation.sniff_audio(bytes(payload[:64]))
    if selected is None:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "录音格式不支持，请更新桌面端后重试")
    demuxer, suffix = selected
    try:
        text = await run_in_threadpool(_transcribe_bytes, bytes(payload), demuxer, suffix)
    except dictation.DictationRejected as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    return {"text": text}
