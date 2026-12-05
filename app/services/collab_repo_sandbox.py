"""Docker protocol and bounded ZIP intake for isolated repository jobs."""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile
import zipfile

MAX_ARCHIVE = 32 * 1024 * 1024
MAX_TREE = 128 * 1024 * 1024
MAX_FILE = 48 * 1024
MAX_PATCH = 256 * 1024
TEST_PROFILES = {"none", "python-unittest"}


def repo_path(value: str) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= 240 or re.search(r'[\\:\x00-\x1f\x7f]', value):
        raise ValueError("文件路径无效")
    parts = value.split("/")
    if any(part.casefold() in {"", ".", "..", ".git"} or part.endswith((" ", ".")) for part in parts):
        raise ValueError("文件路径无效")
    return value


def editable_path(value: str) -> str:
    path = repo_path(value)
    if path.casefold().startswith(".github/"):
        raise ValueError("仓库任务暂不修改 GitHub 自动化配置")
    return path


def archive_entries(archive: zipfile.ZipFile):
    rows = archive.infolist()
    if len(rows) > 8000 or sum(row.file_size for row in rows) > MAX_TREE:
        raise ValueError("仓库文件过多或解包体积超过上限")
    seen, roots = set(), set()
    for row in rows:
        root, _, path = row.filename.rstrip("/").partition("/")
        roots.add(root)
        if len(roots) > 1:
            raise ValueError("仓库压缩包结构无效")
        if not path:
            if not row.is_dir():
                raise ValueError("仓库压缩包缺少根目录")
            continue
        path = repo_path(path)
        if path.casefold() in seen:
            raise ValueError("仓库有重复路径")
        seen.add(path.casefold())
        mode = row.external_attr >> 16
        if row.is_dir():
            continue
        if stat.S_IFMT(mode) not in (0, stat.S_IFREG):
            raise ValueError("仓库暂不支持符号链接或其他特殊文件")
        yield path, row, "100755" if mode & 0o111 else "100644"


def read_selected(archive_bytes: bytes, paths: list[str]) -> dict[str, tuple[str | None, str]]:
    wanted = {editable_path(path): (None, "100644") for path in paths}
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        for path, row, mode in archive_entries(archive):
            if path not in wanted:
                continue
            if row.file_size > MAX_FILE:
                raise ValueError(f"「{path}」超过单文件编辑上限")
            content = archive.read(row).decode("utf-8")
            if "\0" in content:
                raise ValueError("仓库任务仅支持 UTF-8 文本文件")
            wanted[path] = (content, mode)
    return wanted


def run_docker(image: str, job_id: str, archive: bytes, changes: list[dict], profile: str, keep_running) -> dict:
    if not image or image.startswith("-") or not re.fullmatch(r"[A-Za-z0-9._/:@-]{1,240}", image):
        raise ValueError("仓库沙箱镜像配置无效")
    name = "enjiu-repo-" + job_id
    args = ["docker", "run", "--rm", "--pull", "never", "--name", name, "--network", "none", "--read-only",
            "--tmpfs", "/tmp:rw,exec,nosuid,nodev,size=536870912", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", "128", "--memory", "768m",
            "--cpus", "1", "--user", "65534:65534", "-i", image]
    data = json.dumps({"archive": base64.b64encode(archive).decode(), "changes": changes, "profile": profile}).encode()
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    completed = False
    try:
        for attempt in range(125):
            keep_running()
            try:
                out, _ = proc.communicate(input=data if attempt == 0 else None, timeout=1)
                break
            except subprocess.TimeoutExpired:
                continue
        else:
            raise ValueError("仓库沙箱执行超时")
        if proc.returncode or len(out) > MAX_PATCH * 8:
            raise ValueError("仓库沙箱执行失败，请检查镜像与沙箱服务")
        result = json.loads(out)
        if result.get("error"):
            raise ValueError(str(result["error"])[:300])
        completed = True
        return result
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
        if not completed:
            subprocess.run(["docker", "rm", "-f", name], timeout=10, capture_output=True, check=False)


def run_worker(payload: dict) -> dict:
    """Runs inside the job container. Only JSON exits via stdout."""
    raw = base64.b64decode(payload["archive"], validate=True)
    if len(raw) > MAX_ARCHIVE or payload["profile"] not in TEST_PROFILES:
        raise ValueError("仓库任务输入无效")
    with tempfile.TemporaryDirectory(prefix="repo-") as tmp:
        root = Path(tmp) / "checkout"
        root.mkdir()
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for path, row, mode in archive_entries(archive):
                dest = root / PurePosixPath(path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(archive.read(row))
                dest.chmod(0o755 if mode == "100755" else 0o644)
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": tmp, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull, "PYTHONDONTWRITEBYTECODE": "1"}
        if os.name == "nt":
            env.update({key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if key in os.environ})

        def git(*args):
            return subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.autocrlf=false",
                                   "-c", "core.quotePath=false", *args], cwd=root, env=env,
                                  check=True, capture_output=True, timeout=20).stdout

        git("init", "-q")
        (root / ".git" / "info" / "attributes").write_text("* -text -filter -ident -working-tree-encoding diff\n", encoding="utf-8")
        git("add", "-f", "--all")
        git("-c", "user.name=Enjiu", "-c", "user.email=workbench@invalid", "commit", "-qm", "baseline", "--allow-empty")
        for change in payload["changes"]:
            target = root / PurePosixPath(editable_path(change["path"]))
            if change["content"] is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(change["content"].encode("utf-8"))
                target.chmod(0o755 if change["mode"] == "100755" else 0o644)
        git("add", "-f", "--all")
        patch = git("-c", "diff.noprefix=false", "diff", "--cached", "--no-ext-diff", "--no-textconv", "--binary")
        if len(patch) > MAX_PATCH:
            raise ValueError("改动过大，请缩小任务范围")
        status, output = "skipped", ""
        if payload["profile"] == "python-unittest" and patch:
            with tempfile.TemporaryFile() as log:
                try:
                    tested = subprocess.run(["python", "-m", "unittest", "discover"], cwd=root, env=env,
                                            stdout=log, stderr=subprocess.STDOUT, timeout=55, check=False)
                    status = "passed" if tested.returncode == 0 else "failed"
                except subprocess.TimeoutExpired:
                    status = "timeout"
                log.seek(0)
                output = log.read(12_000).decode("utf-8", errors="replace")
        return {"patch": patch.decode("utf-8"), "test_status": status, "test_output": output}


if __name__ == "__main__":
    import sys
    try:
        request = json.loads(sys.stdin.buffer.read(MAX_ARCHIVE * 2))
        print(json.dumps(run_worker(request), ensure_ascii=True))
    except (ValueError, OSError, KeyError, RuntimeError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        print(json.dumps({"error": str(error)[:300]}, ensure_ascii=True))
