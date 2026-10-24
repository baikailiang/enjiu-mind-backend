"""工作流运行输入上传：格式门禁、权限隔离、资产消费、请求体上限。

关键回归点：
- 上传路径不能继承 `/workflows` 的 4MB DSL 闸门（但仍有自己的文件上限）；
- 格式白名单必须是文档节点 / 图片输入 / 上传校验三处的交集；
- `image_input.normalize_refs` 不能再静默丢掉结构化图片项。
"""
import io
import json
import zipfile
from datetime import datetime, timedelta

import pytest

from tests.workflow.conftest import login_as


def _png_bytes(color=(255, 0, 0), size=(12, 12)) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


def _jpeg_with_exif() -> bytes:
    from PIL import Image

    image = Image.new("RGB", (24, 24), (0, 128, 255))
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMake"
    exif[0x0110] = "SecretCameraModel"
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", exif=exif)
    return buffer.getvalue()


def _ooxml_bytes(kind: str, *, macro: bool = False) -> bytes:
    """构造一个能过校验的最小 OOXML（docx / pptx / xlsx 只差必备成员）。"""
    required, macro_member = {
        "docx": ("word/document.xml", "word/vbaProject.bin"),
        "pptx": ("ppt/presentation.xml", "ppt/vbaProject.bin"),
        "xlsx": ("xl/workbook.xml", "xl/vbaProject.bin"),
    }[kind]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr(required, "<root/>")
        if macro:
            zf.writestr(macro_member, b"macro")
    return buffer.getvalue()


def _docx_bytes(*, macro: bool = False) -> bytes:
    return _ooxml_bytes("docx", macro=macro)


@pytest.fixture
def asset_env(alice_env, tmp_path, monkeypatch):
    from app.core.config import settings
    from app.services import workflow_input_service
    from app.services.storage import reset_storage

    monkeypatch.setattr(settings, "STORAGE_LOCAL_ROOT", str(tmp_path / "storage"))
    reset_storage()
    monkeypatch.setattr(workflow_input_service, "SessionLocal", alice_env.session_factory)
    yield alice_env
    reset_storage()


def _create_wf(client, graph):
    resp = client.post("/workflows", json={"name": "输入资产测试", "graph_dsl": graph})
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def _upload(client, workflow_id: int, *, kind: str, filename: str, data: bytes, content_type="application/octet-stream"):
    return client.post(
        f"/workflows/{workflow_id}/inputs",
        data={"kind": kind},
        files={"file": (filename, data, content_type)},
    )


DOC_GRAPH = {
    "version": "1.0",
    "nodes": [
        {"id": "start_1", "type": "start", "title": "开始", "position": {"x": 0, "y": 0},
         "data": {"variables": [{"name": "doc", "type": "document", "required": True}]}},
        {"id": "doc_1", "type": "document_extractor", "title": "提取", "position": {"x": 200, "y": 0},
         "data": {"url": "{{#start_1.doc#}}"}},
        {"id": "end_1", "type": "end", "title": "结束", "position": {"x": 400, "y": 0},
         "data": {"outputs": [{"name": "result", "value": "{{#doc_1.text#}}"}]}},
    ],
    "edges": [
        {"id": "e1", "source": "start_1", "target": "doc_1"},
        {"id": "e2", "source": "doc_1", "target": "end_1"},
    ],
    "features": {},
}

IMAGE_GRAPH = {
    "version": "1.0",
    "nodes": [
        {"id": "start_1", "type": "start", "title": "开始", "position": {"x": 0, "y": 0},
         "data": {"variables": [{"name": "img", "type": "image", "required": True}]}},
        {"id": "end_1", "type": "end", "title": "结束", "position": {"x": 400, "y": 0},
         "data": {"outputs": [{"name": "result", "value": "{{#start_1.img#}}"}]}},
    ],
    "edges": [{"id": "e1", "source": "start_1", "target": "end_1"}],
    "features": {},
}


def test_upload_returns_descriptor_and_content(asset_env):
    client = asset_env.client
    wf_id = _create_wf(client, DOC_GRAPH)
    payload = "第一行\n第二行\n".encode("utf-8")
    resp = _upload(client, wf_id, kind="document", filename="说明.txt", data=payload, content_type="text/plain")
    assert resp.status_code == 200, resp.text
    asset = resp.json()
    assert asset["asset_id"] > 0
    assert asset["kind"] == "document"
    assert asset["name"] == "说明.txt"
    assert asset["ref"] == f"asset://{asset['asset_id']}"
    assert asset["content_url"].endswith(f"/workflows/{wf_id}/inputs/{asset['asset_id']}/content")

    content = client.get(f"/workflows/{wf_id}/inputs/{asset['asset_id']}/content")
    assert content.status_code == 200, content.text
    assert content.content == payload
    assert content.headers["x-content-type-options"] == "nosniff"


def test_upload_accepts_pptx_and_xlsx(asset_env):
    """文档提取节点用 docling，本来就能读 pptx / xlsx —— 上传口不再是瓶颈。"""
    client = asset_env.client
    wf_id = _create_wf(client, DOC_GRAPH)

    pptx = _upload(client, wf_id, kind="document", filename="slides.pptx", data=_ooxml_bytes("pptx"))
    assert pptx.status_code == 200, pptx.text
    assert pptx.json()["name"] == "slides.pptx"

    xlsx = _upload(client, wf_id, kind="document", filename="table.xlsx", data=_ooxml_bytes("xlsx"))
    assert xlsx.status_code == 200, xlsx.text
    assert xlsx.json()["name"] == "table.xlsx"


def test_upload_rejects_unsupported_and_fake_formats(asset_env):
    client = asset_env.client
    wf_id = _create_wf(client, DOC_GRAPH)

    # 老版二进制格式不在白名单（docling 也不认）
    old_ppt = _upload(client, wf_id, kind="document", filename="old.ppt", data=b"\xd0\xcf\x11\xe0fake")
    assert old_ppt.status_code == 400
    assert "不支持的文档格式" in old_ppt.json()["detail"]

    # 扩展名伪装：是个 ZIP 但不是对应的 OOXML
    fake_pptx = _upload(client, wf_id, kind="document", filename="slides.pptx", data=b"PK\x03\x04not-a-ppt")
    assert fake_pptx.status_code == 400
    assert "PPTX" in fake_pptx.json()["detail"]

    fake_xlsx = _upload(client, wf_id, kind="document", filename="table.xlsx", data=b"PK\x03\x04not-excel")
    assert fake_xlsx.status_code == 400
    assert "XLSX" in fake_xlsx.json()["detail"]

    fake_docx = _upload(client, wf_id, kind="document", filename="fake.docx", data=b"PK\x03\x04not-a-word")
    assert fake_docx.status_code == 400
    assert "DOCX" in fake_docx.json()["detail"]

    macro = _upload(client, wf_id, kind="document", filename="macro.docx", data=_docx_bytes(macro=True))
    assert macro.status_code == 400
    assert "宏" in macro.json()["detail"]

    macro_xlsx = _upload(
        client, wf_id, kind="document", filename="macro.xlsx", data=_ooxml_bytes("xlsx", macro=True)
    )
    assert macro_xlsx.status_code == 400
    assert "宏" in macro_xlsx.json()["detail"]

    # 拦截扩展名伪装：GIF 改成 .png 也不行，以魔数为准
    from PIL import Image

    gif = io.BytesIO()
    Image.new("RGB", (8, 8)).save(gif, "GIF")
    gif_resp = _upload(client, wf_id, kind="image", filename="fake.png", data=gif.getvalue())
    assert gif_resp.status_code == 400
    assert "不在支持范围" in gif_resp.json()["detail"]

    # 文本扩展名 + 二进制内容
    bad_text = _upload(client, wf_id, kind="document", filename="fake.txt", data=b"\x00\x01\x02")
    assert bad_text.status_code == 400


def test_image_is_reencoded_and_exif_stripped(asset_env):
    client = asset_env.client
    wf_id = _create_wf(client, IMAGE_GRAPH)
    resp = _upload(
        client, wf_id, kind="image", filename="photo.jpg",
        data=_jpeg_with_exif(), content_type="image/jpeg",
    )
    assert resp.status_code == 200, resp.text
    asset = resp.json()
    assert asset["kind"] == "image"
    assert asset["content_type"] == "image/jpeg"

    content = client.get(f"/workflows/{wf_id}/inputs/{asset['asset_id']}/content")
    assert content.status_code == 200
    from PIL import Image

    with Image.open(io.BytesIO(content.content)) as image:
        assert image.format == "JPEG"
        assert len(image.getexif()) == 0


def test_uploaded_document_is_consumed_by_document_node(asset_env):
    client = asset_env.client
    wf_id = _create_wf(client, DOC_GRAPH)
    text = "产教融合\n第二行"
    asset = _upload(
        client, wf_id, kind="document", filename="课程.md",
        data=text.encode("utf-8"), content_type="text/markdown",
    ).json()

    resp = client.post(
        f"/workflows/{wf_id}/run",
        json={"inputs": {"doc": asset}, "source": "draft"},
    )
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert detail["status"] == "succeeded", detail
    assert detail["outputs"]["result"] == text
    doc_node = next(n for n in detail["node_executions"] if n["node_id"] == "doc_1")
    assert doc_node["execution_metadata"]["inputs"]["asset_id"] == asset["asset_id"]


def test_uploaded_image_start_value_is_descriptor(asset_env):
    client = asset_env.client
    wf_id = _create_wf(client, IMAGE_GRAPH)
    asset = _upload(
        client, wf_id, kind="image", filename="图.png",
        data=_png_bytes(), content_type="image/png",
    ).json()
    resp = client.post(
        f"/workflows/{wf_id}/run",
        json={"inputs": {"img": asset["ref"]}, "source": "draft"},
    )
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert detail["status"] == "succeeded", detail
    assert detail["outputs"]["result"]["asset_id"] == asset["asset_id"]
    assert detail["outputs"]["result"]["kind"] == "image"


def test_cross_tenant_and_cross_workflow_are_blocked(asset_env):
    client = asset_env.client
    wf_id = _create_wf(client, DOC_GRAPH)
    other_wf = _create_wf(client, DOC_GRAPH)
    asset = _upload(
        client, wf_id, kind="document", filename="a.txt", data=b"hello",
    ).json()

    # 同租户另一个工作流：不能拿这个资产运行（start 校验应失败）
    resp = client.post(
        f"/workflows/{other_wf}/run",
        json={"inputs": {"doc": asset}, "source": "draft"},
    )
    assert resp.status_code == 200
    detail = resp.json()
    assert detail["status"] == "failed"
    assert detail["error_code"] == "START_INPUT_INVALID"
    assert "不存在或已过期" in (detail["error_message"] or "")

    # 跨租户：工作流本身不可见，上传与读取都 404
    login_as(asset_env, 2)
    assert _upload(client, wf_id, kind="document", filename="b.txt", data=b"x").status_code == 404
    assert client.get(f"/workflows/{wf_id}/inputs/{asset['asset_id']}/content").status_code == 404


def test_expired_asset_is_rejected_and_purged(asset_env):
    from app.models.workflow_input_asset import WfInputAsset
    from app.services import workflow_input_service
    from app.services.storage import get_storage

    client = asset_env.client
    wf_id = _create_wf(client, DOC_GRAPH)
    asset = _upload(client, wf_id, kind="document", filename="c.txt", data=b"expire me").json()

    with asset_env.session_factory() as db:
        row = db.get(WfInputAsset, asset["asset_id"])
        row.expires_at = datetime.now() - timedelta(minutes=1)
        key = row.storage_key
        db.commit()
    assert get_storage().exists(key)

    resp = client.post(
        f"/workflows/{wf_id}/run",
        json={"inputs": {"doc": asset["ref"]}, "source": "draft"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "failed"
    assert resp.json()["error_code"] == "START_INPUT_INVALID"

    assert client.get(f"/workflows/{wf_id}/inputs/{asset['asset_id']}/content").status_code == 404

    with asset_env.session_factory() as db:
        removed = workflow_input_service.purge_expired(db)
    assert removed == 1
    assert not get_storage().exists(key)
    with asset_env.session_factory() as db:
        assert db.get(WfInputAsset, asset["asset_id"]) is None


def test_oversize_upload_is_rejected(asset_env, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "WORKFLOW_INPUT_MAX_BYTES", 64)
    client = asset_env.client
    wf_id = _create_wf(client, DOC_GRAPH)
    resp = _upload(client, wf_id, kind="document", filename="big.txt", data=b"x" * 65)
    assert resp.status_code == 413


def test_input_upload_path_gets_its_own_body_limit(monkeypatch):
    """5MB 上传能过中间件；同样的请求打到 /run 仍被 4MB 闸门拦下。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.core import request_limits
    from app.core.config import settings

    monkeypatch.setattr(settings, "WORKFLOW_MAX_REQUEST_BODY_BYTES", 1024)
    monkeypatch.setattr(settings, "WORKFLOW_INPUT_MAX_REQUEST_BYTES", 8 * 1024 * 1024)

    app = FastAPI()
    app.add_middleware(request_limits.BodySizeLimitMiddleware)

    @app.post("/api/v1/workflows/1/inputs")
    async def _upload() -> dict:
        return {"ok": True}

    @app.post("/api/v1/workflows/1/run")
    async def _run() -> dict:
        return {"ok": True}

    client = TestClient(app)
    assert client.post("/api/v1/workflows/1/inputs", content=b"x" * (5 * 1024 * 1024)).status_code == 200
    assert client.post("/api/v1/workflows/1/run", content=b"x" * (5 * 1024 * 1024)).status_code == 413
    # 上传自己的上限仍然生效（无 Content-Length 的 chunked 请求按实际字节拦）
    over = client.post(
        "/api/v1/workflows/1/inputs",
        content=iter([b"y" * (9 * 1024 * 1024)]),
        headers={"transfer-encoding": "chunked"},
    )
    assert over.status_code == 413


def test_normalize_refs_recognizes_asset_and_rejects_unknown_dict():
    from app.core.workflow_engine import image_input
    from app.core.workflow_engine.errors import ClassifiedError

    refs = image_input.normalize_refs([
        "https://cdn.example.com/a.png",
        {"url": "https://cdn.example.com/b.jpg"},
        {"image_url": {"url": "https://cdn.example.com/c.webp"}},
        {"asset_id": 42, "kind": "image", "name": "x.png"},
        {"ref": "asset://43"},
        {"url": {"asset_id": 44}},
    ], limit=10)
    assert refs == [
        "https://cdn.example.com/a.png",
        "https://cdn.example.com/b.jpg",
        "https://cdn.example.com/c.webp",
        "asset://42",
        "asset://43",
        "asset://44",
    ]

    with pytest.raises(ClassifiedError) as excinfo:
        image_input.normalize_refs([{"kind": "image", "name": "x.png"}])
    assert "缺少 url / asset_id" in str(excinfo.value)


@pytest.mark.asyncio
async def test_load_image_parts_reads_asset_through_loader():
    from app.core.workflow_engine import image_input

    seen = []

    async def loader(asset_id: int) -> bytes:
        seen.append(asset_id)
        return _png_bytes()

    parts = await image_input.load_image_parts(["asset://7"], asset_loader=loader)
    assert seen == [7]
    assert parts[0].source == "asset"
    assert parts[0].mime == "image/png"
