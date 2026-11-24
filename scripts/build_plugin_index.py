"""构建 DSH 插件市场索引（format 1）与离线制品。

用法：
    python scripts/build_plugin_index.py \
        --manifest deploy/plugin-index/plugins.yaml \
        --out deploy/plugin-index/index.json \
        --dsh-version 0.2.2-rc.2

    # 离线包（npm tarball 依赖闭包 + git 镜像）
    python scripts/build_plugin_index.py ... --offline-bundle dist/plugin-bundle

只读本地清单与公共/私有 registry，不会安装或执行插件代码（--offline-bundle
仅为 npm pack 与 git clone --mirror）。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

NAME_RE = re.compile(r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
COMPARATOR_RE = re.compile(r"^(>=|<=|>|<|=|\^|~)?\s*(.+)$")
MAX_ICON_BYTES = 32 * 1024
MAX_INDEX_BYTES = 128 * 1024 * 1024


class BuildError(Exception):
    pass


def _exe(name: str) -> str:
    """Windows 下 npm/git 是 .cmd/.exe，subprocess 需要完整路径。"""
    return shutil.which(name) or name


def run(args: list[str], *, timeout: int = 600, cwd: Path | None = None,
        env: dict[str, str] | None = None) -> str:
    merged = dict(os.environ)
    if env:
        merged.update(env)
    try:
        proc = subprocess.run(
            args, cwd=cwd, env=merged, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except FileNotFoundError as exc:
        raise BuildError(f"命令不存在：{args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise BuildError(f"命令超时：{' '.join(args[:3])}") from exc
    if proc.returncode != 0:
        raise BuildError(
            f"命令失败（{proc.returncode}）：{' '.join(args[:4])}\n"
            f"{(proc.stderr or proc.stdout or '').strip()[-800:]}"
        )
    return proc.stdout


def _parse_version(text: str) -> tuple[tuple[int, int, int], str]:
    core, _, pre = str(text or "").lstrip("v").partition("-")
    nums = []
    for part in core.split(".")[:3]:
        match = re.match(r"^\d+", part)
        nums.append(int(match.group(0)) if match else 0)
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2]), pre


def _cmp_key(text: str) -> tuple[tuple[int, int, int], tuple[int, str]]:
    core, pre = _parse_version(text)
    return core, (0, pre) if pre else (1, "")


def satisfies(version: str, range_text: str) -> bool:
    value = (range_text or "").strip()
    if not value or value == "*":
        return True
    current = _cmp_key(version)
    for alternative in value.split("||"):
        parts = alternative.strip().split()
        if not parts:
            continue
        try:
            if all(_match(current, part) for part in parts):
                return True
        except Exception:  # noqa: BLE001
            return True
    return False


def _match(current: tuple, token: str) -> bool:
    match = COMPARATOR_RE.match(token)
    if not match:
        return True
    op = match.group(1) or "="
    raw = match.group(2)
    if raw in ("*", "x", "X"):
        return True
    target = _cmp_key(raw)
    if op == "=":
        return current == target
    if op == ">":
        return current > target
    if op == ">=":
        return current >= target
    if op == "<":
        return current < target
    if op == "<=":
        return current <= target
    core, _ = _parse_version(raw)
    major, minor, patch = core
    if op == "^":
        upper = (((major + 1, 0, 0), (1, "")) if major > 0
                 else ((0, minor + 1, 0), (1, "")) if minor > 0
                 else ((0, 0, patch + 1), (1, "")))
    else:
        upper = ((major, minor + 1, 0), (1, ""))
    return target <= current < upper


def npm_view(spec: str, fields: list[str], registry: str) -> dict[str, Any]:
    args = [_exe("npm"), "view", spec, *fields, "--json"]
    if registry:
        args += ["--registry", registry]
    raw = run(args, timeout=60).strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BuildError(f"npm view 返回无法解析：{spec}") from exc
    if isinstance(data, list):
        data = data[-1] if data else {}
    return data if isinstance(data, dict) else {}


def npm_publish_ts(name: str, version: str, registry: str) -> int:
    data = npm_view(name, ["time"], registry)
    raw = str(data.get(version) or data.get("time", {}).get(version) or "")
    if not raw:
        return int(datetime.now(tz=timezone.utc).timestamp())
    try:
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return int(datetime.now(tz=timezone.utc).timestamp())


def _validate_url(value: str, field: str, *, allow_relative: bool = False) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if allow_relative and not urlparse(text).scheme:
        return text
    parsed = urlparse(text)
    if parsed.scheme != "https" or not parsed.netloc:
        raise BuildError(f"{field} 必须是 https 地址：{text}")
    return text


def _icon_value(value: str, base_dir: Path) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    local = (base_dir / text)
    if local.is_file():
        size = local.stat().st_size
        if size > MAX_ICON_BYTES:
            raise BuildError(f"图标超过 32 KiB：{text}")
        suffix = local.suffix.lower()
        mime = {
            ".svg": "image/svg+xml", ".png": "image/png",
            ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
        }.get(suffix)
        if mime is None:
            raise BuildError(f"图标格式不支持：{text}")
        payload = base64.b64encode(local.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{payload}"
    return _validate_url(text, "icon")


def _localized(value: Any, *, required: bool = True) -> Any:
    if isinstance(value, dict):
        if not value:
            if required:
                raise BuildError("title/description 不能为空")
            return ""
        if "en" not in value:
            raise BuildError("title/description 的本地化对象必须包含 en")
        return value
    text = str(value or "")
    if text:
        return text
    if required:
        raise BuildError("title/description 不能为空")
    return ""


def build_npm_entry(entry: dict[str, Any], registry: str) -> dict[str, Any]:
    name = str(entry.get("name") or "")
    version = str(entry.get("version") or "")
    if not NAME_RE.match(name):
        raise BuildError(f"非法包名：{name}")
    if not VERSION_RE.match(version):
        raise BuildError(f"{name} 必须固定精确版本：{version!r}")
    meta = npm_view(f"{name}@{version}", ["version", "engines", "deprecated", "private"],
                    registry)
    if not meta.get("version"):
        raise BuildError(f"registry 上找不到 {name}@{version}")
    if meta.get("deprecated"):
        raise BuildError(f"{name}@{version} 已弃用，不允许上架")
    if meta.get("private"):
        raise BuildError(f"{name} 是私有包，需改用内网 registry 并确认可发布")
    engines = meta.get("engines") if isinstance(meta.get("engines"), dict) else {}
    source: dict[str, Any] = {"type": "npm"}
    if registry:
        source["registry"] = registry
    version_entry: dict[str, Any] = {
        "version": version,
        "publishTimestamp": npm_publish_ts(name, version, registry),
        "source": source,
    }
    if engines:
        version_entry["engines"] = engines
    return {
        "name": name,
        "version_entry": version_entry,
        "engines": engines,
    }


def build_git_entry(entry: dict[str, Any]) -> dict[str, Any]:
    name = str(entry.get("name") or "")
    url = _validate_url(str(entry.get("url") or ""), "git url")
    commit = str(entry.get("commit") or "")
    if not NAME_RE.match(name):
        raise BuildError(f"非法包名：{name}")
    if not COMMIT_RE.match(commit):
        raise BuildError(f"{name} 的 git commit 必须是 7-40 位十六进制")
    version = str(entry.get("version") or "0.0.0")
    if not VERSION_RE.match(version):
        raise BuildError(f"{name} 的 version 不合法：{version!r}")
    source: dict[str, Any] = {"type": "git", "url": url, "commit": commit}
    path = str(entry.get("path") or "").strip()
    if path:
        source["path"] = path
    version_entry: dict[str, Any] = {
        "version": version,
        "publishTimestamp": int(datetime.now(tz=timezone.utc).timestamp()),
        "source": source,
    }
    engines_dsh = str(entry.get("engines_dsh") or "").strip()
    if engines_dsh:
        version_entry["engines"] = {"dsh": engines_dsh}
    return {"name": name, "version_entry": version_entry,
            "engines": version_entry.get("engines") or {}}


def check_compat(name: str, version: str, engines: dict[str, Any], dsh_version: str) -> None:
    wanted = str(engines.get("dsh") or "").strip()
    if wanted and dsh_version and not satisfies(dsh_version, wanted):
        raise BuildError(
            f"{name}@{version} 要求 dsh {wanted}，构建目标 {dsh_version} 不满足"
        )


def mirror_npm(entries: list[dict[str, Any]], out_dir: Path, registry: str) -> dict[str, Any]:
    packages = {entry["name"]: entry["version_entry"]["version"]
                for entry in entries if entry["version_entry"]["source"]["type"] == "npm"}
    if not packages:
        return {}
    npm_dir = out_dir / "npm"
    npm_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dsh-plugin-mirror-") as tmp:
        work = Path(tmp)
        (work / "package.json").write_text(json.dumps({
            "name": "enjiu-plugin-mirror", "private": True, "dependencies": packages,
        }, indent=2), encoding="utf-8")
        args = [_exe("npm"), "install", "--package-lock-only", "--ignore-scripts",
                "--no-audit", "--no-fund"]
        if registry:
            args += ["--registry", registry]
        run(args, cwd=work)
        lock = json.loads((work / "package-lock.json").read_text(encoding="utf-8"))
        resolved: dict[str, str] = {}
        for key, meta in (lock.get("packages") or {}).items():
            if not key.startswith("node_modules/") or not isinstance(meta, dict):
                continue
            version = str(meta.get("version") or "")
            if not version:
                continue
            name = key[len("node_modules/"):]
            resolved[name] = version
        artifacts: dict[str, str] = {}
        for name, version in sorted(resolved.items()):
            pack_args = [_exe("npm"), "pack", f"{name}@{version}", "--json",
                         "--pack-destination", str(npm_dir)]
            if registry:
                pack_args += ["--registry", registry]
            raw = run(pack_args, cwd=work)
            try:
                packed = json.loads(raw)
                file_name = str(packed[0]["filename"])
            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
                raise BuildError(f"npm pack 输出无法解析：{name}@{version}") from exc
            target = npm_dir / Path(file_name).name
            if not target.is_file():
                raise BuildError(f"npm pack 未产出 {name}@{version}")
            artifacts[name] = _sha256(target)
    return {"npm": artifacts}


def mirror_git(entries: list[dict[str, Any]], out_dir: Path) -> dict[str, Any]:
    git_dir = out_dir / "git"
    artifacts: dict[str, str] = {}
    for entry in entries:
        source = entry["version_entry"]["source"]
        if source.get("type") != "git":
            continue
        name = entry["name"]
        target = git_dir / f"{name}.git"
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            shutil.rmtree(target)
        run([_exe("git"), "clone", "--mirror", source["url"], str(target)], timeout=600)
        commit = source["commit"]
        run([_exe("git"), "-C", str(target), "cat-file", "-e", f"{commit}^{{commit}}"],
            timeout=60)
        artifacts[name] = commit
    return {"git": artifacts}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build(args: argparse.Namespace) -> None:
    manifest_path = Path(args.manifest).resolve()
    if not manifest_path.is_file():
        raise BuildError(f"清单不存在：{manifest_path}")
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    raw_plugins = manifest.get("plugins") or []
    if not isinstance(raw_plugins, list):
        raise BuildError("plugins 必须是列表")
    dsh_version = (args.dsh_version or os.environ.get("DSH_NPM_VERSION")
                   or os.environ.get("DSH_REF", "").removeprefix("dsh-v"))
    categories = manifest.get("categories") or {}
    base_dir = manifest_path.parent

    built: list[dict[str, Any]] = []
    resolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_plugins:
        if not isinstance(raw, dict):
            raise BuildError("plugins 条目必须是对象")
        source = str(raw.get("source") or "npm").lower()
        entry = (build_git_entry(raw) if source == "git"
                 else build_npm_entry(raw, args.registry))
        name = entry["name"]
        if name in seen:
            raise BuildError(f"插件重复：{name}")
        seen.add(name)
        check_compat(name, entry["version_entry"]["version"], entry["engines"], dsh_version)
        plugin: dict[str, Any] = {
            "name": name,
            "title": _localized(raw.get("title") or name),
            "description": _localized(raw.get("description") or "", required=False),
            "icon": _icon_value(raw.get("icon") or "", base_dir),
            "author": str(raw.get("author") or ""),
            "homepage": _validate_url(raw.get("homepage") or "", "homepage"),
            "versions": [entry["version_entry"]],
        }
        repository = str(raw.get("repository") or "")
        if repository:
            plugin["repository"] = {"url": _validate_url(repository, "repository")}
            directory = str(raw.get("repository_directory") or "")
            if directory:
                plugin["repository"]["directory"] = directory
        category = str(raw.get("category") or "")
        if category:
            if categories and category not in categories:
                raise BuildError(f"{name} 使用了未声明的分类：{category}")
            plugin["metadata"] = {"category": category}
        built.append(plugin)
        resolved.append(entry)
        print(f"[index] {name}@{entry['version_entry']['version']} "
              f"({entry['version_entry']['source']['type']})")

    index: dict[str, Any] = {
        "format": 1,
        "title": _localized(manifest.get("title") or {"en": "Team plugins"}),
        "plugins": built,
    }
    if manifest.get("description"):
        index["description"] = _localized(manifest["description"])
    if categories:
        index["metadata"] = {"categories": categories}

    out_path = Path(args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(index, ensure_ascii=False, indent=2) + "\n"
    if len(payload.encode("utf-8")) > MAX_INDEX_BYTES:
        raise BuildError("索引超过 128 MiB，请拆分或改用外链图标")
    out_path.write_text(payload, encoding="utf-8")
    print(f"[index] 写入 {out_path}（{len(built)} 个插件）")

    if args.offline_bundle:
        bundle = Path(args.offline_bundle).resolve()
        bundle.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out_path, bundle / "index.json")
        icons = bundle / "icons"
        if icons.exists():
            shutil.rmtree(icons)
        icons.mkdir()
        artifacts: dict[str, Any] = {"bundle_id": str(manifest.get("bundle_id") or ""),
                                     "built_at": datetime.now(tz=timezone.utc).isoformat(),
                                     "dsh_version": dsh_version,
                                     "index_sha256": _sha256(out_path)}
        artifacts.update(mirror_npm(resolved, bundle, args.registry))
        artifacts.update(mirror_git(resolved, bundle))
        (bundle / "manifest.json").write_text(
            json.dumps(artifacts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"[bundle] 写入 {bundle}")


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 DSH 插件市场索引与离线制品")
    parser.add_argument("--manifest",
                        default="deploy/plugin-index/plugins.yaml")
    parser.add_argument("--out",
                        default="deploy/plugin-index/index.json")
    parser.add_argument("--registry", default=os.environ.get("PLUGIN_NPM_REGISTRY", ""))
    parser.add_argument("--dsh-version", default="",
                        help="目标 DSH 版本；默认取 DSH_NPM_VERSION / DSH_REF")
    parser.add_argument("--offline-bundle", default="",
                        help="产出离线包目录（npm tarball + git 镜像）")
    args = parser.parse_args()
    try:
        build(args)
    except BuildError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
