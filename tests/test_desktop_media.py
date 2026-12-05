from io import BytesIO
from uuid import uuid4
import wave

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_permission_context
from app.api.v1.endpoints import desktop_media as endpoint
from app.db.session import get_db
from app.models.desktop_media import DesktopMediaJob
from app.services import audio_transcriber, desktop_media, picture_ocr, vlm_client
from app.services.permission_service import PermissionContext
from app.services.storage.local import LocalStorage
from app.services.transcript import TranscriptSegment
from app.tasks import desktop_media_tasks as worker


def test_media_upload_worker_cache_and_owner_scope(tmp_path, monkeypatch):
    db_engine = create_engine(f"sqlite:///{tmp_path / 'desktop_media.sqlite'}")
    DesktopMediaJob.__table__.create(db_engine)
    sessions = sessionmaker(bind=db_engine)
    storage = LocalStorage(tmp_path / "objects")
    dispatched = []
    monkeypatch.setattr(endpoint.process_media, "delay", dispatched.append)
    monkeypatch.setattr(endpoint, "get_storage", lambda: storage)
    monkeypatch.setattr(worker, "get_storage", lambda: storage)
    monkeypatch.setattr(worker, "SessionLocal", sessions)
    monkeypatch.setattr(worker.ai_model_service, "get_default_model", lambda *a, **kw: None)
    monkeypatch.setattr(picture_ocr, "ocr_image", lambda path: "LOT 63021")
    monkeypatch.setattr(vlm_client, "is_configured", lambda *a, **kw: True)
    monkeypatch.setattr(vlm_client, "describe_frames", lambda *a, **kw: "A white inventory label on a shipping box.")

    image_bytes = BytesIO()
    image = Image.new("RGB", (440, 120), "white")
    ImageDraw.Draw(image).text((20, 25), "LOT 63021", fill="black", font_size=46)
    image.save(image_bytes, format="PNG")

    def database():
        with sessions() as db:
            yield db

    def context(request: Request):
        return PermissionContext(user_id=int(request.headers.get("x-test-user", "1")), tenant_id=7)

    app = FastAPI()
    app.include_router(endpoint.router)
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_permission_context] = context
    root = "/desktop-media/"
    with TestClient(app) as client:
        def upload(asset_id, **kwargs):
            return client.post(root + asset_id, params={"filename": "标签.png"}, content=image_bytes.getvalue(), **kwargs)

        asset_id = uuid4().hex
        assert upload(asset_id).json()["state"] == "queued"
        assert dispatched == [asset_id]
        assert client.get(root + asset_id, headers={"x-test-user": "2"}).status_code == 404
        assert client.delete(root + asset_id, headers={"x-test-user": "2"}).status_code == 204
        worker.process_media.run(asset_id)
        result = client.get(root + asset_id).json()["result"]
        assert result["coverage"] == ["ocr", "visual"]
        assert "63021" in result["evidence"][0]["text"]
        with sessions() as db:
            assert db.get(DesktopMediaJob, asset_id).source_key is None

        assert upload(uuid4().hex).json()["message"] == "已复用解析结果"
        other_id = uuid4().hex
        assert upload(other_id, headers={"x-test-user": "2"}).json()["state"] == "queued"
        with sessions() as db:
            other_key = db.get(DesktopMediaJob, other_id).source_key
        assert client.delete(root + other_id, headers={"x-test-user": "2"}).status_code == 204
        worker.process_media.run(other_id)
        assert client.get(root + other_id, headers={"x-test-user": "2"}).json()["state"] == "cancelled"
        assert not storage.exists(other_key)
        assert client.post(root + uuid4().hex, params={"filename": "fake.mp4"},
                           content=b"#EXTM3U").status_code == 415
    db_engine.dispose()


def test_audio_preserves_transcript_timecodes_and_restricts_demuxer(tmp_path, monkeypatch):
    source = tmp_path / "meeting.wav"
    with wave.open(str(source), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x00" * 16000)
    fixture_segment = TranscriptSegment(start_ms=150, end_ms=940, text="周五完成验收")

    def recognize(path, *, input_format):
        assert path == source and input_format == "wav"
        return audio_transcriber.Transcript(segments=[fixture_segment], info=None)

    monkeypatch.setattr(audio_transcriber, "transcribe", recognize)
    result = desktop_media.analyze(source, tmp_path, "audio", None, lambda *_: None)
    assert result["durationMs"] == 1000
    assert result["evidence"] == [{"kind": "speech", "text": "周五完成验收",
                                  "startMs": 150, "endMs": 940, "speaker": None}]


def test_silent_video_extracts_real_frames_and_records_visual_range(tmp_path, monkeypatch):
    from app.services import ffmpeg_tool

    source = tmp_path / "walkthrough.mp4"
    ffmpeg_tool.run(["-f", "lavfi", "-i", "color=red:s=64x48:r=10:d=4",
                     "-c:v", "mpeg4", str(source)], what="生成测试视频")
    monkeypatch.setattr(vlm_client, "is_configured", lambda *a, **kw: True)

    def describe(frames, **kwargs):
        assert frames and all(frame.is_file() for frame in frames)
        with Image.open(frames[0]) as shot:
            red, green, blue = shot.getpixel((20, 20))
            assert red > 200 and green < 45 and blue < 45
        return "画面为红色"

    monkeypatch.setattr(vlm_client, "describe_frames", describe)
    result = desktop_media.analyze(source, tmp_path, "video", None, lambda *_: None)
    assert result["coverage"] == ["visual"]
    assert result["durationMs"] == 4000
    assert result["evidence"][0]["text"] == "画面为红色"
    assert result["evidence"][0]["startMs"] == 0
    assert result["evidence"][0]["endMs"] == 4000
