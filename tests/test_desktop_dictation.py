from io import BytesIO
import wave

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_permission_context
from app.api.v1.endpoints import desktop_dictation as endpoint
from app.services import audio_transcriber, dictation
from app.services.audio_transcriber import Transcript
from app.services.permission_service import PermissionContext
from app.services.transcript import TranscriptSegment


def wav_bytes(seconds: float = 1.0, rate: int = 16000) -> bytes:
    buffer = BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x00" * int(rate * seconds))
    return buffer.getvalue()


def client() -> TestClient:
    app = FastAPI()
    app.include_router(endpoint.router)
    app.dependency_overrides[get_permission_context] = lambda: PermissionContext(user_id=1, tenant_id=7)
    return TestClient(app)


def post(payload: bytes, name: str = "voice.webm", mime: str = "audio/webm"):
    # 桌面主进程按 application/octet-stream 直传，文件名只放在查询串里
    return client().post(
        "/desktop-dictation/transcribe",
        params={"filename": name},
        content=payload,
        headers={"Content-Type": mime},
    )


def test_transcribe_uses_real_container_and_cleans_temp_file(monkeypatch):
    seen = {}

    def recognize(path, *, input_format):
        seen["path"] = path
        seen["suffix"] = path.suffix
        seen["input_format"] = input_format
        seen["exists"] = path.exists()
        return Transcript(
            segments=[
                TranscriptSegment(start_ms=0, end_ms=400, text="周五前交付"),
                TranscriptSegment(start_ms=400, end_ms=900, text="记得带上报价单"),
            ],
            info=None,
        )

    monkeypatch.setattr(audio_transcriber, "transcribe", recognize)
    response = post(wav_bytes(1.0), name="用户随手写的文件名.webm", mime="audio/webm")
    assert response.status_code == 200
    assert response.json() == {"text": "周五前交付记得带上报价单"}
    # 扩展名和 MIME 都是假的，实际按 WAV 解码
    assert seen["input_format"] == "wav"
    assert seen["suffix"] == ".wav"
    assert seen["exists"] is True
    # 转写用的临时文件在响应返回前已删除
    assert not seen["path"].exists()


def test_rejects_empty_and_unknown_payloads(monkeypatch):
    monkeypatch.setattr(audio_transcriber, "transcribe", lambda *a, **kw: Transcript([], None))
    assert post(b"").status_code == 400
    assert post(b"#EXTM3U\nnot audio").status_code == 415


def test_rejects_oversized_and_empty_speech(monkeypatch):
    monkeypatch.setattr(dictation, "MAX_BYTES", 64)
    assert post(wav_bytes(1.0)).status_code == 413
    monkeypatch.setattr(dictation, "MAX_BYTES", 8 * 1024 * 1024)
    monkeypatch.setattr(audio_transcriber, "transcribe", lambda *a, **kw: Transcript([], None))
    response = post(wav_bytes(1.0))
    assert response.status_code == 422
    assert response.json()["detail"] == "未识别到语音内容"


def test_rejects_too_long_and_too_short_recordings(monkeypatch):
    monkeypatch.setattr(audio_transcriber, "transcribe", lambda *a, **kw: Transcript([], None))
    monkeypatch.setattr(dictation, "MAX_SECONDS", 1.0)
    assert post(wav_bytes(3.0)).status_code == 413
    monkeypatch.setattr(dictation, "MAX_SECONDS", 120.0)
    assert post(wav_bytes(0.1)).status_code == 422


def test_reports_asr_failure_as_retryable_status(monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("模型未就绪")

    monkeypatch.setattr(audio_transcriber, "transcribe", broken)
    response = post(wav_bytes(1.0))
    assert response.status_code == 503
    assert response.json()["detail"] == "语音识别失败，请稍后重试"


def test_joins_english_sentences_with_a_space():
    transcript = Transcript(
        segments=[
            TranscriptSegment(0, 100, text="Send the report"),
            TranscriptSegment(100, 200, text="before Friday"),
        ],
        info=None,
    )
    assert dictation.join_text(transcript) == "Send the report before Friday"
