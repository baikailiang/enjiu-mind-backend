"""专家包（enjiu-expert-1）解析与校验。

包是 tar.gz，只允许四类文件：
    plugin.json
    agents/<agentName>.md
    skills/<skillId>/SKILL.md
    skills/<skillId>/actions.json
    resources/<name>.md|txt|docx

不执行任何包内代码；服务端只做结构、路径、大小和字段校验，运行期工具/连接器
白名单由桌面端再次校验。
"""

from __future__ import annotations

import hashlib
import io
import json
import posixpath
import re
import tarfile
from dataclasses import dataclass
from typing import Any

from app.services.skill_action_package import ACTION_FILE, validate_skill_actions

MAX_ARCHIVE = 32 * 1024 * 1024
MAX_FILES = 200
MAX_TOTAL = 64 * 1024 * 1024
MAX_FILE = 10 * 1024 * 1024
MAX_PROMPT_CHARS = 60_000

BUNDLE_RE = re.compile(r"^[a-z][a-z0-9-]{2,48}$")
AGENT_RE = re.compile(r"^[a-z][a-z0-9-]{1,47}$")
SEMVER_RE = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}$")
TOOL_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
CONNECTOR_RE = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
RESOURCE_RE = re.compile(r"^resources/[^\\/:*?\"<>|\x00-\x1f]{1,100}\.(md|txt|docx)$")
SKILL_RESOURCE_RE = re.compile(r"^skills/([a-z][a-z0-9-]{1,47})/resources/[^\\/:*?\"<>|\x00-\x1f]{1,100}\.(md|txt|docx)$")
SKILL_FILE_RE = re.compile(r"^skills/([a-z][a-z0-9-]{1,47})/SKILL\.md$")
ACTION_FILE_RE = re.compile(r"^skills/([a-z][a-z0-9-]{1,47})/" + re.escape(ACTION_FILE) + r"$")
AGENT_FILE_RE = re.compile(r"^agents/([a-z][a-z0-9-]{1,47})\.md$")


class ExpertPackageError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ExpertPackage:
    bundle: str
    semver: str
    plugin: dict[str, Any]
    agent_md: str
    files: dict[str, bytes]
    sha256: str
    fingerprint: str
    prompt_chars: int
    file_count: int
    size: int

    @property
    def display_name(self) -> str:
        return str(self.plugin.get("displayName") or self.bundle)

    @property
    def profession(self) -> str:
        return str(self.plugin.get("profession") or "")

    @property
    def description(self) -> str:
        return str(self.plugin.get("displayDescription") or "")

    @property
    def category(self) -> str:
        return str(self.plugin.get("category") or self.profession or "")

    @property
    def tags(self) -> list[str]:
        return [str(item) for item in self.plugin.get("tags") or []]

    @property
    def resource_id(self) -> str:
        return str(self.plugin.get("resourceId") or "")


def _fail(code: str, message: str) -> None:
    raise ExpertPackageError(code, message)


def _text(value: Any, field: str, *, limit: int, required: bool = False) -> str:
    if not isinstance(value, str):
        if required:
            _fail("PACKAGE_BAD_PLUGIN", f"{field} 必须是字符串")
        return ""
    text = value.strip()
    if required and not text:
        _fail("PACKAGE_BAD_PLUGIN", f"{field} 不能为空")
    if len(text) > limit:
        _fail("PACKAGE_BAD_PLUGIN", f"{field} 超过 {limit} 字符")
    return text


def _string_list(
    value: Any, field: str, *, limit: int, item_limit: int, pattern: re.Pattern[str] | None = None
) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > limit:
        _fail("PACKAGE_BAD_PLUGIN", f"{field} 必须是最多 {limit} 项的数组")
    seen: list[str] = []
    for item in value:
        if not isinstance(item, str):
            _fail("PACKAGE_BAD_PLUGIN", f"{field} 只能包含字符串")
        text = item.strip()
        if not text or len(text) > item_limit or (pattern and not pattern.fullmatch(text)):
            _fail("PACKAGE_BAD_PLUGIN", f"{field} 含无效值：{text[:40]}")
        if text in seen:
            _fail("PACKAGE_BAD_PLUGIN", f"{field} 含重复值：{text}")
        seen.append(text)
    return seen


def _limits(value: Any) -> dict[str, int]:
    if value is None:
        return {"timeoutSeconds": 900, "maxToolCalls": 48}
    if not isinstance(value, dict):
        _fail("PACKAGE_BAD_PLUGIN", "permissions.limits 必须是对象")
    out: dict[str, int] = {}
    for key, upper in (("timeoutSeconds", 86_400), ("maxToolCalls", 10_000)):
        raw = value.get(key, 900 if key == "timeoutSeconds" else 48)
        if not isinstance(raw, int) or isinstance(raw, bool) or not 1 <= raw <= upper:
            _fail("PACKAGE_BAD_PLUGIN", f"permissions.limits.{key} 超出范围")
        out[key] = raw
    return out


def _plugin(plugin: dict[str, Any], skill_files: dict[str, bytes]) -> tuple[str, str, int]:
    if plugin.get("format") != "enjiu-expert-1":
        _fail("PACKAGE_BAD_PLUGIN", "plugin.json 的 format 必须是 enjiu-expert-1")
    if plugin.get("expertType") not in (None, "agent"):
        _fail("PACKAGE_TEAM_UNSUPPORTED", "不支持团队型专家")
    for key in ("teamInfo", "memberAgents", "leadAgent"):
        if key in plugin:
            _fail("PACKAGE_TEAM_UNSUPPORTED", "不支持团队型专家字段：" + key)

    bundle = _text(plugin.get("bundle"), "bundle", limit=64, required=True)
    if not BUNDLE_RE.fullmatch(bundle) or bundle.endswith("-"):
        _fail("PACKAGE_BAD_PLUGIN", "bundle 只能是小写字母/数字/连字符，3–49 位且不能以连字符结尾")

    semver = _text(plugin.get("version"), "version", limit=32, required=True)
    if not SEMVER_RE.fullmatch(semver):
        _fail("PACKAGE_BAD_PLUGIN", "version 必须是 x.y.z 形式的语义版本")

    display_name = _text(plugin.get("displayName"), "displayName", limit=60, required=True)
    if not display_name:
        _fail("PACKAGE_BAD_PLUGIN", "displayName 不能为空")
    profession = _text(plugin.get("profession"), "profession", limit=40)
    _text(plugin.get("displayDescription"), "displayDescription", limit=5000)
    _text(plugin.get("category"), "category", limit=40)
    _string_list(plugin.get("tags"), "tags", limit=10, item_limit=24)
    _string_list(plugin.get("quickPrompts"), "quickPrompts", limit=10, item_limit=200)
    _text(plugin.get("defaultInitPrompt"), "defaultInitPrompt", limit=2000)

    agent_name = _text(plugin.get("agentName"), "agentName", limit=48, required=True)
    if not AGENT_RE.fullmatch(agent_name):
        _fail("PACKAGE_BAD_PLUGIN", "agentName 只能是小写字母/数字/连字符，2–48 位")
    agents = plugin.get("agents")
    if not isinstance(agents, list) or agents != [agent_name]:
        _fail("PACKAGE_BAD_PLUGIN", "agents 必须且只能包含 agentName（不支持专家团）")
    if f"agents/{agent_name}.md" not in skill_files:
        _fail("PACKAGE_MISSING_AGENT", f"缺少 agents/{agent_name}.md")

    resource_id = plugin.get("resourceId")
    if resource_id is not None:
        text = _text(resource_id, "resourceId", limit=64)
        if text and not re.fullmatch(r"ex_[A-Za-z0-9_-]{4,64}", text):
            _fail("PACKAGE_BAD_PLUGIN", "resourceId 无效")
    if plugin.get("avatar"):
        _fail("PACKAGE_BAD_FILE", "P0 专家包暂不支持头像文件")

    permissions = plugin.get("permissions") or {}
    if not isinstance(permissions, dict):
        _fail("PACKAGE_BAD_PLUGIN", "permissions 必须是对象")
    tools = _string_list(permissions.get("tools"), "permissions.tools", limit=50, item_limit=64, pattern=TOOL_RE)
    _string_list(
        permissions.get("connectors"), "permissions.connectors",
        limit=10, item_limit=64, pattern=CONNECTOR_RE,
    )
    _limits(permissions.get("limits"))

    skills = plugin.get("skills") or []
    if not isinstance(skills, list) or len(skills) > 20:
        _fail("PACKAGE_BAD_PLUGIN", "skills 必须是最多 20 项的数组")
    declared: set[str] = set()
    for item in skills:
        raw_id = item if isinstance(item, str) else item.get("id") if isinstance(item, dict) else None
        if not isinstance(raw_id, str) or not AGENT_RE.fullmatch(raw_id):
            _fail("PACKAGE_BAD_PLUGIN", "skills 含无效 id")
        if raw_id in declared:
            _fail("PACKAGE_BAD_PLUGIN", f"skills 含重复 id：{raw_id}")
        declared.add(raw_id)
        if f"skills/{raw_id}/SKILL.md" not in skill_files:
            _fail("PACKAGE_MISSING_SKILL", f"缺少 skills/{raw_id}/SKILL.md")
        item_tools = item.get("tools") if isinstance(item, dict) else None
        if item_tools is not None:
            for tool in _string_list(
                item_tools, f"skills[{raw_id}].tools", limit=20, item_limit=64, pattern=TOOL_RE
            ):
                if tool not in tools:
                    _fail("PACKAGE_BAD_PLUGIN", f"技能 {raw_id} 声明了专家未授权的工具：{tool}")

    orphans = {
        name for name in skill_files
        if SKILL_FILE_RE.fullmatch(name) and SKILL_FILE_RE.fullmatch(name).group(1) not in declared
    }
    if orphans:
        _fail("PACKAGE_BAD_PLUGIN", "存在未在 skills 中声明的技能文件")
    orphan_resources = {
        name for name in skill_files
        if (match := SKILL_RESOURCE_RE.fullmatch(name)) and match.group(1) not in declared
    }
    if orphan_resources:
        _fail("PACKAGE_BAD_PLUGIN", "存在未在 skills 中声明的技能资源文件")

    refs = plugin.get("skillRefs")
    if refs is not None:
        if not isinstance(refs, list) or len(refs) > 20:
            _fail("PACKAGE_BAD_PLUGIN", "skillRefs 必须是最多 20 项的数组")
        for ref in refs:
            if not isinstance(ref, dict):
                _fail("PACKAGE_BAD_PLUGIN", "skillRefs 每项必须是对象")
            if not isinstance(ref.get("id"), str) or not AGENT_RE.fullmatch(ref["id"]):
                _fail("PACKAGE_BAD_PLUGIN", "skillRefs.id 无效")
            if not isinstance(ref.get("version"), str) or not re.fullmatch(
                r"\d{1,4}(\.\d{1,4}){0,2}", ref["version"]
            ):
                _fail("PACKAGE_BAD_PLUGIN", "skillRefs.version 无效")
            if ref.get("loading") not in (None, "required", "on-demand"):
                _fail("PACKAGE_BAD_PLUGIN", "skillRefs.loading 只能是 required / on-demand")

    return bundle, semver, len(tools)


def parse_expert_package(data: bytes) -> ExpertPackage:
    if not data:
        _fail("PACKAGE_EMPTY", "专家包为空")
    if len(data) > MAX_ARCHIVE:
        _fail("PACKAGE_TOO_LARGE", f"专家包不能超过 {MAX_ARCHIVE // 1024 // 1024} MiB")

    files: dict[str, bytes] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            members = archive.getmembers()
            if len(members) > MAX_FILES:
                _fail("PACKAGE_TOO_MANY_FILES", f"专家包文件数不能超过 {MAX_FILES}")
            for member in members:
                name = member.name.replace("\\", "/")
                if name.startswith("./"):
                    name = name[2:]
                if not name or ".." in name.split("/") or posixpath.isabs(name):
                    _fail("PACKAGE_BAD_PATH", "专家包含非法路径")
                if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
                    _fail("PACKAGE_BAD_PATH", "专家包不允许链接或特殊文件")
                if member.isdir():
                    continue
                if not member.isfile():
                    _fail("PACKAGE_BAD_PATH", "专家包包含不支持的文件类型")
                if not (
                    name == "plugin.json"
                    or bool(AGENT_FILE_RE.fullmatch(name))
                    or bool(SKILL_FILE_RE.fullmatch(name))
                    or bool(ACTION_FILE_RE.fullmatch(name))
                    or bool(SKILL_RESOURCE_RE.fullmatch(name))
                    or bool(RESOURCE_RE.fullmatch(name))
                ):
                    _fail("PACKAGE_BAD_FILE", f"专家包包含不允许的文件：{name}")
                if name in files:
                    _fail("PACKAGE_BAD_PATH", f"专家包包含重复文件：{name}")
                size = int(member.size or 0)
                if size > MAX_FILE:
                    _fail("PACKAGE_TOO_LARGE", f"单个文件不能超过 {MAX_FILE // 1024 // 1024} MiB：{name}")
                total += size
                if total > MAX_TOTAL:
                    _fail("PACKAGE_TOO_LARGE", "专家包解压后总大小超出限制")
                handle = archive.extractfile(member)
                if handle is None:
                    _fail("PACKAGE_BAD_PATH", f"无法读取文件：{name}")
                content = handle.read()
                if len(content) != size:
                    _fail("PACKAGE_BAD_PATH", f"文件大小不一致：{name}")
                files[name] = content
    except ExpertPackageError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        _fail("PACKAGE_BAD_ARCHIVE", "专家包不是有效的 tar.gz：" + str(exc)[:120])

    raw_plugin = files.get("plugin.json")
    if raw_plugin is None:
        _fail("PACKAGE_MISSING_PLUGIN", "专家包缺少 plugin.json")
    try:
        plugin = json.loads(raw_plugin.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _fail("PACKAGE_BAD_PLUGIN", "plugin.json 不是有效 UTF-8 JSON：" + str(exc)[:80])
    if not isinstance(plugin, dict):
        _fail("PACKAGE_BAD_PLUGIN", "plugin.json 必须是对象")

    bundle, semver, _ = _plugin(plugin, files)
    for name, content in files.items():
        match = ACTION_FILE_RE.fullmatch(name)
        if match is None:
            continue
        if f"skills/{match.group(1)}/SKILL.md" not in files:
            _fail("PACKAGE_BAD_ACTIONS", "脚本动作必须属于专家包中的技能")
        try:
            validate_skill_actions(content)
        except (ValueError, RecursionError) as exc:
            _fail("PACKAGE_BAD_ACTIONS", f"技能动作清单无效：{str(exc)[:120]}")

    agent_name = str(plugin["agentName"])
    prompt_parts: list[str] = []
    try:
        agent_md = files[f"agents/{agent_name}.md"].decode("utf-8")
        prompt_parts.append(agent_md)
        for name, content in files.items():
            if SKILL_FILE_RE.fullmatch(name):
                prompt_parts.append(content.decode("utf-8"))
    except UnicodeDecodeError:
        _fail("PACKAGE_BAD_FILE", "专家提示词或技能文件必须是 UTF-8 文本")
    prompt_chars = sum(len(part) for part in prompt_parts)
    if prompt_chars > MAX_PROMPT_CHARS:
        _fail("PACKAGE_PROMPT_TOO_LARGE", f"专家提示词与技能合计不能超过 {MAX_PROMPT_CHARS} 字符")

    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(files[name]).digest())
    fingerprint = digest.hexdigest()

    return ExpertPackage(
        bundle=bundle,
        semver=semver,
        plugin=plugin,
        agent_md=agent_md,
        files=files,
        sha256=hashlib.sha256(data).hexdigest(),
        fingerprint=fingerprint,
        prompt_chars=prompt_chars,
        file_count=len(files),
        size=len(data),
    )