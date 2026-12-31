"""
技能包（Skill Packs）服务层。

职责：把「一个符合 Agent Skills 标准的目录」**读进来、查干净、存起来、读出去**。

    zip / git / 市场 / 界面自建
              │
              ▼
    ① 归一化（找 SKILL.md → 以它所在目录为包根）
    ② 解析 frontmatter + 校验（name/description 规则）
    ③ 安全扫描（脚本、外联、危险命令）
    ④ 存对象存储（MinIO/S3）+ 写索引（skill_packs / skill_pack_files）

设计约定（见 docs/skill-pack-design.md）：
- **文件为正本，DB 只做索引**：存储适配器没有「按前缀列对象」的能力，
  所以「包里有哪些文件」由 `skill_pack_files` 表充当清单；
- 自建与导入同构（自建也产出标准 SKILL.md 包）；
- 脚本默认关（`scripts_enabled=False`），全局总闸 `SKILL_SCRIPT_ENABLED` 可整体关闭；
- 不做跨租户共享，一切按 tenant 收口。
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path, PurePosixPath
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
import yaml
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.skill_pack import (
    SKILL_FILE_KIND_ASSET,
    SKILL_FILE_KIND_OTHER,
    SKILL_FILE_KIND_REFERENCE,
    SKILL_FILE_KIND_SCRIPT,
    SKILL_FILE_KIND_SKILL_MD,
    SKILL_IMPORT_FAILED,
    SKILL_IMPORT_OK,
    SKILL_IMPORT_REJECTED,
    SKILL_SOURCE_VALUES,
    SKILL_STATUS_PENDING,
    SkillPack,
    SkillPackFile,
    SkillPackImport,
)
from app.services.storage import StorageError, get_storage

SKILL_MD_NAME = "SKILL.md"

#: 合法的 name：小写字母/数字，单个连字符分隔，不能首尾或连续连字符
_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

#: 兜底当作脚本的扩展名（约定是放 scripts/，但根目录散放的也认）
_SCRIPT_EXTS = {
    ".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".ts",
    ".rb", ".ps1", ".bat", ".cmd", ".pl", ".php",
}

#: 安全扫描规则：命中即打标（在文本类文件里扫）
_RISK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("network", re.compile(r"https?://|\brequests\b|\burllib\b|\bhttpx\b|\bfetch\s*\(|\bcurl\b|\bwget\b|\bsocket\b", re.I)),
    ("shell_exec", re.compile(r"\bsubprocess\b|\bos\.system\b|\bos\.popen\b|\bexec\s*\(|\beval\s*\(|child_process|\bsystem\s*\(", re.I)),
    ("file_write", re.compile(r"open\s*\([^)]*['\"][wa]|\bshutil\b|\bos\.remove\b|\bos\.unlink\b|rmtree|writeFile|unlinkSync|fs\.rm|rm\s+-rf", re.I)),
    ("absolute_path", re.compile(r"/etc/|/root/|C:\\\\|\.\./|~/", re.I)),
    ("env_access", re.compile(r"os\.environ|process\.env|getenv\s*\(", re.I)),
)

#: 需要单独警告的高危标记组合（两个一起出现 → 高风险）
_HIGH_RISK_PAIR = ("network", "shell_exec")


class SkillPackError(Exception):
    """技能包统一异常。`code` 供端点映射成 HTTP 状态与文案。"""

    def __init__(self, message: str, *, code: str = "SKILL_PACK_ERROR", detail: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.detail = detail or {}


# ── 数据结构 ────────────────────────────────────────────────────────────────


@dataclass
class SkillManifest:
    """SKILL.md 的 frontmatter + 正文。"""

    name: str = ""
    description: str = ""
    license: Optional[str] = None
    compatibility: Optional[str] = None
    metadata: dict[str, str] = field(default_factory=dict)
    allowed_tools: str = ""
    body: str = ""

    def to_skill_md(self) -> str:
        """把 manifest 还原成一份标准 SKILL.md（自建/导出用）。"""
        meta: dict[str, Any] = {"name": self.name, "description": self.description}
        if self.license:
            meta["license"] = self.license
        if self.compatibility:
            meta["compatibility"] = self.compatibility
        if self.metadata:
            meta["metadata"] = dict(self.metadata)
        if self.allowed_tools:
            meta["allowed-tools"] = self.allowed_tools
        front = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
        return f"---\n{front}\n---\n\n{self.body.strip()}\n"


@dataclass
class PackFileMeta:
    path: str
    size: int
    kind: str
    risk_flags: list[str] = field(default_factory=list)


@dataclass
class PackAnalysis:
    """一次「归一化 + 校验 + 扫描」的完整结果。"""

    manifest: SkillManifest
    files: list[PackFileMeta]
    #: **归一化后**的文件内容（已剥掉包根前缀、SKILL.md 大小写统一）。
    #: 落存储必须用它 —— 用原始路径会把包目录名重复拼进 key。
    normalized: dict[str, bytes] = field(default_factory=dict)
    dir_name: str = ""
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def script_count(self) -> int:
        return sum(1 for f in self.files if f.kind == SKILL_FILE_KIND_SCRIPT)

    @property
    def risk_level(self) -> str:
        """low / medium / high。"""
        flagged = [f for f in self.files if f.risk_flags]
        for f in flagged:
            if set(_HIGH_RISK_PAIR).issubset(set(f.risk_flags)):
                return "high"
        if self.script_count or flagged:
            return "medium"
        return "low"


# ── ① 解析 / ② 校验 ─────────────────────────────────────────────────────────

_FRONTMATTER_RE = re.compile(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?(.*)$", re.S)


def parse_skill_md(text: str) -> SkillManifest:
    """解析一份 SKILL.md（YAML frontmatter + Markdown 正文）。"""
    content = (text or "").lstrip("\ufeff").replace("\r\n", "\n")
    match = _FRONTMATTER_RE.match(content)
    if not match:
        raise SkillPackError(
            "SKILL.md 缺少 YAML frontmatter（文件必须以 --- 开头，内含 name 与 description）",
            code="SKILL_MD_NO_FRONTMATTER",
        )
    try:
        raw_meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise SkillPackError(f"SKILL.md 的 frontmatter 不是合法 YAML：{exc}", code="SKILL_MD_BAD_YAML") from exc
    if not isinstance(raw_meta, dict):
        raise SkillPackError("SKILL.md 的 frontmatter 必须是键值对", code="SKILL_MD_BAD_FRONTMATTER")

    meta = raw_meta.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}

    def _opt(key: str) -> Optional[str]:
        value = raw_meta.get(key)
        return None if value is None else str(value).strip()

    return SkillManifest(
        name=str(raw_meta.get("name") or "").strip(),
        description=str(raw_meta.get("description") or "").strip(),
        license=_opt("license"),
        compatibility=_opt("compatibility"),
        metadata={str(k): str(v) for k, v in meta.items()},
        allowed_tools=str(raw_meta.get("allowed-tools") or "").strip(),
        body=match.group(2) or "",
    )


def strip_frontmatter(text: str) -> str:
    """去掉正文开头已经存在的 YAML frontmatter，只留 Markdown 本体。

    详情接口返回的 `body` 是**整份 SKILL.md**（含 frontmatter），编辑器会把它原样
    提交回来；`SkillManifest.to_skill_md()` 又会在最前面写一段新的 frontmatter。
    不剥离的话，每保存一次就多叠一段 `--- name: ... ---`。
    """
    content = (text or "").lstrip("\ufeff").replace("\r\n", "\n")
    match = _FRONTMATTER_RE.match(content)
    if not match:
        return content
    return (match.group(2) or "").lstrip("\n")


def validate_manifest(manifest: SkillManifest, *, dir_name: Optional[str] = None) -> list[str]:
    """按 Agent Skills 规范校验必填字段。返回错误列表（空 = 通过）。

    规范要求 `name` 与**包目录名一致** —— 从 zip / git 导入时目录名是外来的，
    对不上就明确拦下，避免"装进来一个名字对不上的包"。
    """
    errors: list[str] = []
    name = manifest.name
    if not name:
        errors.append("SKILL.md 缺少必填字段 name")
    else:
        if len(name) > 64:
            errors.append("name 超过 64 字符")
        if not _NAME_RE.match(name):
            errors.append("name 只能由小写字母、数字和单个连字符组成，且不能以连字符开头/结尾")
    if not manifest.description:
        errors.append("SKILL.md 缺少必填字段 description（需写清「做什么」和「什么时候用」）")
    elif len(manifest.description) > 1024:
        errors.append("description 超过 1024 字符")
    if manifest.compatibility and len(manifest.compatibility) > 500:
        errors.append("compatibility 超过 500 字符")
    if dir_name and name and dir_name != name:
        errors.append(f"包目录名（{dir_name}）必须与 SKILL.md 的 name（{name}）一致")
    return errors


# ── ③ 分类与安全扫描 ────────────────────────────────────────────────────────


def classify_file(path: str) -> str:
    rel = path.replace("\\", "/").lstrip("./")
    low = rel.lower()
    if low == "skill.md":
        return SKILL_FILE_KIND_SKILL_MD
    head = rel.split("/", 1)[0]
    if head == "scripts":
        return SKILL_FILE_KIND_SCRIPT
    if head == "references":
        return SKILL_FILE_KIND_REFERENCE
    if head == "assets":
        return SKILL_FILE_KIND_ASSET
    if PurePosixPath(rel).suffix.lower() in _SCRIPT_EXTS:
        return SKILL_FILE_KIND_SCRIPT
    return SKILL_FILE_KIND_OTHER


def scan_file(path: str, data: bytes) -> list[str]:
    """对单个文件做文本级安全扫描，返回命中的风险标记。"""
    if b"\x00" in data[:4096]:  # 二进制跳过
        return []
    try:
        text = data.decode("utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        return []
    flags = [name for name, pat in _RISK_PATTERNS if pat.search(text)]
    return flags


def _content_type(path: str) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    return {
        ".md": "text/markdown; charset=utf-8",
        ".json": "application/json",
        ".txt": "text/plain; charset=utf-8",
        ".yaml": "text/yaml; charset=utf-8",
        ".yml": "text/yaml; charset=utf-8",
    }.get(suffix, "application/octet-stream")


# ── ① 归一化：以 SKILL.md 所在目录为包根 ─────────────────────────────────────


def analyze_pack(raw_files: dict[str, bytes], *, expected_name: Optional[str] = None) -> PackAnalysis:
    """把「一堆相对路径文件」归一化成标准包结构并体检。

    归一化规则：找到路径最浅的 SKILL.md，以它所在目录为**包根**，
    其余文件统一剥掉这层前缀；包外的文件直接丢弃（zip 里常见的多余目录）。
    """
    if not raw_files:
        raise SkillPackError("包里没有文件", code="SKILL_PACK_EMPTY")

    candidates = sorted(
        (p for p in raw_files if PurePosixPath(p).name.lower() == SKILL_MD_NAME.lower()),
        key=lambda p: len(PurePosixPath(p).parts),
    )
    if not candidates:
        raise SkillPackError(
            "包内找不到 SKILL.md（技能包根目录必须有它）", code="SKILL_MD_MISSING"
        )
    skill_path = candidates[0]
    root = PurePosixPath(skill_path).parent
    prefix = "" if str(root) == "." else f"{root}/"

    files: dict[str, bytes] = {}
    for path, data in raw_files.items():
        if prefix:
            if not path.startswith(prefix):
                continue  # 包根之外的文件丢弃
            rel = path[len(prefix):]
        else:
            rel = path
        if not rel:
            continue
        # 统一 SKILL.md 的大小写，下游只认这一个 key
        if PurePosixPath(rel).name.lower() == SKILL_MD_NAME.lower():
            rel = SKILL_MD_NAME
        files[rel] = data

    if SKILL_MD_NAME not in files:
        raise SkillPackError("归一化后仍找不到 SKILL.md", code="SKILL_MD_MISSING")

    manifest = parse_skill_md(files[SKILL_MD_NAME].decode("utf-8", errors="replace"))
    dir_name = "" if not prefix else prefix.rstrip("/").split("/")[-1]

    errors = validate_manifest(manifest, dir_name=dir_name or None)
    warnings: list[str] = []
    if expected_name and manifest.name and manifest.name != expected_name:
        warnings.append(f"包内 name（{manifest.name}）与预期（{expected_name}）不一致，已以包内为准")

    metas: list[PackFileMeta] = []
    candidates.sort()
    for rel in sorted(files):
        data = files[rel]
        kind = classify_file(rel)
        flags = scan_file(rel, data) if kind == SKILL_FILE_KIND_SCRIPT else []
        metas.append(PackFileMeta(path=rel, size=len(data), kind=kind, risk_flags=flags))

    return PackAnalysis(
        manifest=manifest, files=metas, normalized=files,
        dir_name=dir_name, errors=errors, warnings=warnings,
    )


# ── zip 打包 / 解包（含 zip-slip 防护）───────────────────────────────────────


def unpack_zip_bytes(data: bytes) -> dict[str, bytes]:
    """解压 zip 为 {相对路径: 内容}。带 zip-slip 防护与大小限制。"""
    if len(data) > settings.SKILL_PACK_MAX_BYTES:
        raise SkillPackError(
            f"压缩包超过上限 {settings.SKILL_PACK_MAX_BYTES // 1048576}MB", code="SKILL_PACK_TOO_LARGE"
        )
    files: dict[str, bytes] = {}
    total = 0
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillPackError("不是有效的 zip 文件", code="SKILL_PACK_BAD_ZIP") from exc

    with archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            base = PurePosixPath(name).name
            if name.startswith("__MACOSX/") or base.startswith("._"):
                continue  # macOS 元数据
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise SkillPackError(f"压缩包内存在绝对路径（疑似 zip-slip）：{name}", code="SKILL_PACK_BAD_PATH")
            parts = PurePosixPath(name).parts
            if ".." in parts:
                raise SkillPackError(f"压缩包内存在越界路径（疑似 zip-slip）：{name}", code="SKILL_PACK_BAD_PATH")
            if info.file_size > settings.SKILL_PACK_MAX_FILE_BYTES:
                raise SkillPackError(
                    f"包内文件超过单文件上限（{settings.SKILL_PACK_MAX_FILE_BYTES // 1048576}MB）：{name}",
                    code="SKILL_FILE_TOO_LARGE",
                )
            total += info.file_size
            if total > settings.SKILL_PACK_MAX_BYTES:
                raise SkillPackError("解压后总大小超过上限", code="SKILL_PACK_TOO_LARGE")
            files[name] = archive.read(info)
    if not files:
        raise SkillPackError("压缩包里没有文件", code="SKILL_PACK_EMPTY")
    return files


def pack_files_to_zip(name: str, files: dict[str, bytes]) -> bytes:
    """把 {相对路径: 内容} 打成 zip，统一放在 `{name}/` 目录下（标准形态）。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in sorted(files):
            zf.writestr(f"{name}/{rel}", files[rel])
    return buf.getvalue()


# ── git 克隆 / 市场 ─────────────────────────────────────────────────────────


def _assert_public_host(url: str) -> None:
    """SSRF 防护：git 地址 / 市场地址不允许指向内网（同步版）。"""
    host = urlparse(url).hostname
    if not host:
        raise SkillPackError(f"无法从地址解析主机名：{url[:120]}", code="SKILL_URL_INVALID")
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        candidates = [i[4][0] for i in infos]
    except socket.gaierror as exc:
        raise SkillPackError(f"域名解析失败：{host}", code="SKILL_URL_INVALID") from exc
    for text in candidates:
        try:
            ip = ip_address(text)
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise SkillPackError(
                f"禁止访问内网地址 {text}（SSRF 防护）", code="SKILL_URL_BLOCKED", detail={"host": host}
            )


def clone_repo(url: str, *, ref: Optional[str] = None) -> Path:
    """浅克隆一个仓库到临时目录。调用方负责删除返回的目录。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https", "git"):
        raise SkillPackError("只支持 http(s) / git 协议的仓库地址", code="SKILL_URL_INVALID")
    if parsed.scheme in ("http", "https"):
        _assert_public_host(url)

    dest = Path(tempfile.mkdtemp(prefix="skill_git_"))
    git_exe = shutil.which("git")
    cmd = [git_exe or "git", "clone", "--depth", "1", "--single-branch"]
    if ref:
        cmd += ["--branch", ref]
    cmd += [url, str(dest)]
    # 只**覆盖**必要项，其余继承当前进程环境。
    # 早先这里只传 PATH / GIT_TERMINAL_PROMPT / GIT_ASKPASS 三个变量，等于把环境裁光：
    # Windows 缺 SystemRoot 会让 git 无法解析域名（getaddrinfo 失败），
    # 各平台缺 HTTP(S)_PROXY 则让需要代理的网络直接不通。
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "echo",
        "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
    }
    if git_exe:
        env["PATH"] = os.pathsep.join([str(Path(git_exe).parent), env.get("PATH", "")])
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=settings.SKILL_GIT_TIMEOUT_SECONDS, env=env,
        )
    except FileNotFoundError as exc:
        shutil.rmtree(dest, ignore_errors=True)
        raise SkillPackError("服务器未安装 git，无法从仓库导入", code="SKILL_GIT_MISSING") from exc
    except subprocess.TimeoutExpired as exc:
        shutil.rmtree(dest, ignore_errors=True)
        raise SkillPackError(f"git 克隆超时（{settings.SKILL_GIT_TIMEOUT_SECONDS}s）", code="SKILL_GIT_TIMEOUT") from exc
    if proc.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        raise SkillPackError(f"git 克隆失败：{(proc.stderr or '').strip()[:300]}", code="SKILL_GIT_FAILED")
    return dest


def read_tree_files(root: Path) -> dict[str, bytes]:
    """把仓库目录读成 {相对路径: 内容}（跳过 .git，超限即停）。"""
    files: dict[str, bytes] = {}
    total = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(".git/") or "/.git/" in rel:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        total += len(data)
        if total > settings.SKILL_PACK_MAX_BYTES:
            raise SkillPackError("仓库内容超过大小上限，请改用 zip 只上传需要的技能目录", code="SKILL_PACK_TOO_LARGE")
        files[rel] = data
    if not files:
        raise SkillPackError("仓库里没有文件", code="SKILL_PACK_EMPTY")
    return files


def _manifest_name_of(files: dict[str, bytes], md_path: str) -> str:
    """取某个 SKILL.md frontmatter 里的 name（小写）；解析不了就返回空串。

    这里吞掉异常是故意的：本函数只服务于「按名字挑目录」的二次匹配，
    内容是否合法由后面的 analyze_pack 统一判定，不在挑选阶段抢答。
    """
    raw = files.get(md_path) or b""
    try:
        return parse_skill_md(raw.decode("utf-8", errors="replace")).name.strip().lower()
    except Exception:  # noqa: BLE001 - 解析失败只影响匹配，不影响最终校验
        return ""


def _name_variants(name: str) -> list[str]:
    """名字的「逐段去前缀」候选，从长到短。

    skills.sh 的 skillId 常带 vendor/repo 前缀（`vercel-react-best-practices`），
    而仓库目录往往只有后半段（`react-best-practices`）。按 `-` 逐段剥离并依次尝试，
    保证「保留得越完整的候选越优先」。
    """
    parts = [p for p in name.replace("_", "-").split("-") if p]
    return ["-".join(parts[i:]) for i in range(len(parts))]


def select_skill_from_repo(files: dict[str, bytes], skill_name: Optional[str]) -> dict[str, bytes]:
    """在仓库里挑出目标技能的目录（含 SKILL.md 的那一层）。

    匹配顺序（越靠前越可信）：

    1. 目录名 == skill_name
    2. frontmatter 的 `name` == skill_name —— skills.sh 的 skillId 就是它，
       所以市场安装靠这一步对上，哪怕目录名被改写过（`react-best-practices`
       的 frontmatter name 是 `vercel-react-best-practices`）
    3. 逐段去掉 `-` 前缀后再比目录名 / frontmatter name
    4. 互为后缀（`react` ⇄ `vercel-react`）
    5. 仓库里只有一个 SKILL.md —— 没有歧义，直接用

    都不中则**报错并列出可用目录**。早先这里是「匹配不上就回退到第一个
    SKILL.md」，结果点 A 装成了 B（点 `vercel-react-best-practices`，
    实际落库 `vercel-composition-patterns`），且界面还提示安装成功。
    """
    md_paths = sorted(
        (p for p in files if PurePosixPath(p).name.lower() == SKILL_MD_NAME.lower()),
        key=lambda p: len(PurePosixPath(p).parts),
    )
    if not md_paths:
        raise SkillPackError("仓库里找不到 SKILL.md", code="SKILL_MD_MISSING")

    want = (skill_name or "").strip().strip("/").lower()
    if not want:
        chosen = md_paths[0]
    else:
        dirs = {p: PurePosixPath(p).parent.name.lower() for p in md_paths}
        fm_cache: dict[str, str] = {}

        def fm(p: str) -> str:
            if p not in fm_cache:
                fm_cache[p] = _manifest_name_of(files, p)
            return fm_cache[p]

        def pick(pred) -> Optional[str]:
            for path in md_paths:
                if pred(path):
                    return path
            return None

        chosen = pick(lambda p: dirs[p] == want)
        if chosen is None:
            chosen = pick(lambda p: fm(p) == want)
        if chosen is None:
            for cand in _name_variants(want)[1:]:
                chosen = pick(lambda p, c=cand: dirs[p] == c)
                if chosen is None:
                    chosen = pick(lambda p, c=cand: fm(p) == c)
                if chosen:
                    break
        if chosen is None:
            for path in md_paths:
                for cand in (dirs[path], fm(path)):
                    if cand and (cand.endswith("-" + want) or want.endswith("-" + cand)):
                        chosen = path
                        break
                if chosen:
                    break
        if chosen is None:
            if len(md_paths) == 1:
                chosen = md_paths[0]
            else:
                available = "、".join(sorted({d for d in dirs.values() if d}) or ["(仓库根目录)"])
                raise SkillPackError(
                    f"仓库里没有名为「{skill_name}」的技能；可用目录：{available}",
                    code="SKILL_NOT_FOUND",
                )

    root = PurePosixPath(chosen).parent
    prefix = "" if str(root) == "." else f"{root}/"
    return {
        (p[len(prefix):] if prefix else p): data
        for p, data in files.items()
        if (not prefix or p.startswith(prefix))
    }


def search_market(query: str, *, limit: int = 20) -> list[dict[str, Any]]:
    """搜 skills.sh 市场（服务端代理，前端不直连第三方）。"""
    base = (settings.SKILL_MARKET_BASE_URL or "").rstrip("/")
    if not base:
        raise SkillPackError("未配置技能市场地址", code="SKILL_MARKET_DISABLED")
    try:
        with httpx.Client(timeout=settings.SKILL_MARKET_TIMEOUT_SECONDS) as client:
            resp = client.get(f"{base}/api/search", params={"q": query})
            resp.raise_for_status()
            payload = resp.json()
    except Exception as exc:  # noqa: BLE001 - 第三方不可达不该把 500 抛给用户
        raise SkillPackError(f"技能市场暂时不可用：{exc}", code="SKILL_MARKET_UNAVAILABLE") from exc

    items = payload.get("skills") or payload.get("results") or []
    out: list[dict[str, Any]] = []
    for item in items[: max(1, limit)]:
        if not isinstance(item, dict):
            continue
        source = str(item.get("topSource") or item.get("source") or "").strip()
        # 上游只给 id/source/skillId/name/installs，没有描述，所以这里也不再造一个空字段
        out.append(
            {
                "name": str(item.get("name") or ""),
                "installs": int(item.get("installs") or 0),
                "source": source,  # owner/repo
                "install_url": f"https://github.com/{source}" if source else "",
            }
        )
    return out


# ── 对象存储（文件为正本）───────────────────────────────────────────────────


def pack_storage_prefix(tenant_id: Optional[int], name: str) -> str:
    """对象 key 前缀，沿用仓库 `tenants/{id}/...` 的多租户隔离规范。"""
    return f"tenants/{int(tenant_id or 1)}/skill_packs/{name}"


def save_pack_files(pack: SkillPack, files: dict[str, bytes]) -> None:
    """把整包写入对象存储（覆盖式重建，先清同前缀，避免残留旧文件）。"""
    prefix = pack_storage_prefix(pack.tenant_id, pack.name)
    storage = get_storage()
    try:
        storage.delete_prefix(prefix)
        for rel, data in files.items():
            storage.save_bytes(f"{prefix}/{rel}", data, content_type=_content_type(rel))
    except StorageError as exc:
        raise SkillPackError(f"写入对象存储失败：{exc}", code="SKILL_STORAGE_FAILED") from exc
    pack.storage_prefix = prefix


def load_pack_files(db: Session, pack: SkillPack) -> dict[str, bytes]:
    """按索引读回整包（存储驱动没有「按前缀列对象」，所以用文件表当清单）。"""
    prefix = pack.storage_prefix or pack_storage_prefix(pack.tenant_id, pack.name)
    storage = get_storage()
    out: dict[str, bytes] = {}
    rows = db.scalars(select(SkillPackFile).where(SkillPackFile.pack_id == pack.id)).all()
    for row in rows:
        try:
            with storage.open(f"{prefix}/{row.path}") as handle:
                out[row.path] = handle.read()
        except StorageError:
            continue  # 存储里缺失的文件跳过，不让导出整体失败
    return out


def delete_pack_files(pack: SkillPack) -> None:
    prefix = pack.storage_prefix or pack_storage_prefix(pack.tenant_id, pack.name)
    try:
        get_storage().delete_prefix(prefix)
    except StorageError:
        pass


# ── 落库编排（所有来源的唯一入口）───────────────────────────────────────────


def record_import(
    db: Session, *, tenant_id: Optional[int], source_type: str, source_ref: Optional[str],
    operator_id: Optional[int], result: str, message: str = "", pack_id: Optional[int] = None,
) -> None:
    db.add(
        SkillPackImport(
            pack_id=pack_id, tenant_id=tenant_id, source_type=source_type,
            source_ref=(source_ref or "")[:500] or None, operator_id=operator_id,
            result=result, message=message[:2000],
        )
    )


def create_or_replace_pack(
    db: Session,
    *,
    tenant_id: Optional[int],
    owner_id: Optional[int],
    files: dict[str, bytes],
    source_type: str,
    source_url: Optional[str] = None,
    display_name: Optional[str] = None,
    expected_name: Optional[str] = None,
    replace: bool = False,
    extra_metadata: Optional[dict[str, str]] = None,
) -> tuple[SkillPack, PackAnalysis]:
    """导入 / 自建的**统一落库入口**：体检 → 写存储 → 更新索引。

    校验不通过抛 SkillPackError（端点转 400）；同名且不允许覆盖抛 409 语义。
    `extra_metadata` 用于并入**平台侧来源信息**（如 SkillHub 的授权要求），
    与 SKILL.md 自带的 metadata 合并后一起写进 `metadata_json`。
    """
    if source_type not in SKILL_SOURCE_VALUES:
        raise SkillPackError(f"不支持的来源类型：{source_type}", code="SKILL_SOURCE_INVALID")

    analysis = analyze_pack(files, expected_name=expected_name)
    if analysis.errors:
        raise SkillPackError(
            "技能包不符合 Agent Skills 规范：" + "；".join(analysis.errors),
            code="SKILL_PACK_INVALID",
            detail={"errors": analysis.errors},
        )

    name = analysis.manifest.name
    existing = db.scalar(
        select(SkillPack).where(SkillPack.tenant_id == tenant_id, SkillPack.name == name)
    )
    if existing is not None and not replace:
        raise SkillPackError(f"已存在同名技能包「{name}」", code="SKILL_PACK_EXISTS")

    pack = existing or SkillPack(tenant_id=tenant_id, name=name)
    pack.owner_id = pack.owner_id or owner_id
    pack.display_name = (display_name or pack.display_name or name).strip()
    pack.description = analysis.manifest.description
    pack.source_type = source_type
    if source_url:
        pack.source_url = source_url[:500]
    pack.license = analysis.manifest.license
    pack.compatibility = analysis.manifest.compatibility
    pack.metadata_json = json.dumps(
        {**analysis.manifest.metadata, **(extra_metadata or {})}, ensure_ascii=False
    )
    pack.allowed_tools = analysis.manifest.allowed_tools
    pack.status = SKILL_STATUS_PENDING
    # 重新导入 = 内容可能变了，脚本开关回到默认关（要开得管理员再确认一次）
    pack.scripts_enabled = False
    pack.file_count = len(analysis.files)
    pack.script_count = analysis.script_count
    if existing is None:
        db.add(pack)
        db.flush()  # 拿 id

    # ⚠️ 必须用**归一化后**的内容：原始路径还带着包目录那一层，
    # 直接写会在对象 key 里把包名重复拼一次（prefix 本身已含包名）。
    save_pack_files(pack, analysis.normalized)

    db.execute(delete(SkillPackFile).where(SkillPackFile.pack_id == pack.id))
    for meta in analysis.files:
        db.add(
            SkillPackFile(
                pack_id=pack.id, tenant_id=tenant_id, path=meta.path, size=meta.size,
                kind=meta.kind, risk_flags=json.dumps(meta.risk_flags, ensure_ascii=False),
            )
        )

    record_import(
        db, tenant_id=tenant_id, source_type=source_type, source_ref=source_url,
        operator_id=owner_id, result=SKILL_IMPORT_OK, pack_id=pack.id,
        message=f"导入成功：{len(analysis.files)} 个文件，其中脚本 {analysis.script_count} 个",
    )
    db.commit()
    db.refresh(pack)
    return pack, analysis


# ── AI 草拟：从示例 / 录音反推技能包 ────────────────────────────────────────

_DRAFT_SYSTEM = (
    "你是 Agent Skills 规范专家。用户会给你一段「做某件事的过程示例」（可能是文字说明、"
    "对话记录，或录音转写）。请据此写出一份**标准的 SKILL.md**。\n"
    "硬性要求：\n"
    "1. 必须以下面三行开头（YAML frontmatter）：--- / name 与 description / ---；\n"
    "2. name 只能用小写字母、数字和单个连字符，≤64 字符，**取一个能当目录名的英文短名**；\n"
    "3. description ≤1024 字符，必须同时说清「这个技能做什么」和「什么时候该用它」；\n"
    "4. frontmatter 之后是 Markdown 正文，写成**可执行的步骤说明**（分步骤、可直接照做），"
    "不要写给人看的介绍；\n"
    "5. 只输出 SKILL.md 内容本身，不要加任何解释、不要用代码块包裹。"
)


def _extract_skill_md(text: str) -> str:
    """从模型回复里抠出 SKILL.md 正文。

    容忍三种常见形态：整份被 ``` 包裹、前面带解释文字、裸 SKILL.md。

    **只在整份内容被代码块包裹时才脱壳**。早先是「出现任意代码块就取第一个」，
    结果把正文里的模板示例（周报模板、配置片段）当成整份 SKILL.md 抽出来，
    真正的 frontmatter 被丢掉，接口报「缺少 YAML frontmatter」——正文里带
    代码块的模型（DeepSeek 尤其明显）必然踩中。
    """
    value = (text or "").strip()
    wrapped = re.match(r"^```(?:markdown|md)?\s*\n(.*?)\n?```\s*$", value, re.S)
    if wrapped:
        value = wrapped.group(1).strip()
    if not value.startswith("---"):
        start = value.find("---")
        if start > 0:
            value = value[start:]
    # 前面带解释文字时，末尾可能残留整体包裹的闭合围栏。
    # 只在围栏数为奇数（说明它没有配对的开头）时才裁掉，避免误删正文里
    # 最后一个完整代码块的闭合行。
    if value.endswith("```") and value.count("```") % 2 == 1:
        value = value[:-3].rstrip()
    return value


def draft_manifest_from_text(
    db: Session, *, tenant_id: Optional[int], source_text: str, hints: str = "", model_id: Optional[int] = None
) -> SkillManifest:
    """用大模型把一段「过程说明/示例」反推成 SKILL.md。"""
    from app.services.chat_model_service import resolve_chat_llm
    from app.services.summary_service import chat_text

    if not (source_text or "").strip():
        raise SkillPackError("请先提供示例内容（过程说明 / 对话记录 / 录音转写）", code="SKILL_DRAFT_NO_INPUT")

    configured = model_id or (settings.SKILL_DRAFT_MODEL_ID or None)
    try:
        cfg = resolve_chat_llm(db, configured, tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001
        raise SkillPackError(f"没有可用的大模型：{exc}", code="SKILL_DRAFT_NO_MODEL") from exc

    prompt = f"【用户补充说明】\n{hints.strip() or '（无）'}\n\n【过程示例】\n{source_text.strip()[:12000]}"
    # DeepSeek 默认开启思考：反推属于「照规范重组」，思考收益低还会让延迟翻倍，
    # 显式关掉。其他厂商不传 extra_body，保持各自原有的默认行为。
    from app.services import thinking_params

    _vendor = (cfg.provider or "").lower()
    extra_body = (
        thinking_params.thinking_body("off", vendor=_vendor, model=cfg.model)
        if _vendor == "deepseek"
        else None
    )
    try:
        reply = chat_text(
            [{"role": "system", "content": _DRAFT_SYSTEM}, {"role": "user", "content": prompt}],
            api_base=cfg.api_base, api_key=cfg.api_key, model=cfg.model,
            extra_body=extra_body,
        )
    except Exception as exc:  # noqa: BLE001
        raise SkillPackError(f"大模型调用失败：{exc}", code="SKILL_DRAFT_LLM_FAILED") from exc

    return parse_skill_md(_extract_skill_md(reply))


def transcribe_audio_text(path: Path) -> str:
    """把录音转成文字（复用导入链路的 ASR 服务）。"""
    from app.services.audio_transcriber import transcribe

    try:
        transcript = transcribe(path)
    except Exception as exc:  # noqa: BLE001
        raise SkillPackError(f"录音转写失败：{exc}", code="SKILL_DRAFT_ASR_FAILED") from exc
    lines = [str(getattr(seg, "text", "") or "").strip() for seg in (transcript.segments or [])]
    text = "\n".join(line for line in lines if line)
    if not text:
        raise SkillPackError("录音里没有识别出内容", code="SKILL_DRAFT_ASR_EMPTY")
    return text
