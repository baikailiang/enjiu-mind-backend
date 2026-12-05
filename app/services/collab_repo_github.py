"""GitHub access for collaboration jobs. Credentials stay in this process."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from pathlib import Path
import re
import time
from urllib.parse import quote, urlsplit

import httpx
from fastapi import HTTPException
from jose import jwt
from sqlalchemy import select

from app.core.config import settings
from app.core.secret_box import decrypt_secret
from app.models.connector_market import BINDING_STATUS_CONNECTED, ConnectorOAuthBinding
from app.services.collab_repo_sandbox import MAX_ARCHIVE

API = "https://api.github.com"


def repository_name(value: str) -> str:
    value = value.strip().removeprefix("https://github.com/").rstrip("/").removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", value) or value.split("/", 1)[1] in (".", ".."):
        raise HTTPException(400, "请输入 GitHub 的 owner/repo")
    return value


def branch_name(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,149}", value) or ".." in value or any(
        not part or part.startswith(".") or part.endswith(".lock") for part in value.split("/")
    ) or value.endswith("."):
        raise HTTPException(400, "目标分支名称无效")
    return value


def actor_token(db, tenant_id: int, user_id: int) -> str | None:
    binding = db.scalar(select(ConnectorOAuthBinding).where(
        ConnectorOAuthBinding.tenant_id == tenant_id, ConnectorOAuthBinding.user_id == user_id,
        ConnectorOAuthBinding.slug == "github", ConnectorOAuthBinding.status == BINDING_STATUS_CONNECTED,
    ))
    if not binding or not binding.access_token_enc:
        return None
    if binding.expires_at:
        expires = binding.expires_at.replace(tzinfo=timezone.utc) if binding.expires_at.tzinfo is None else binding.expires_at
        if expires <= datetime.now(timezone.utc):
            return None
    try:
        return decrypt_secret(binding.access_token_enc)
    except Exception:
        return None


def _headers(token: str | None) -> dict[str, str]:
    return {"Accept": "application/vnd.github+json", **({"Authorization": "Bearer " + token} if token else {})}


def _request(method: str, path: str, token: str | None, *, accepted=(200,), **kwargs):
    try:
        response = httpx.request(method, API + path, headers=_headers(token), timeout=12.0, **kwargs)
    except httpx.HTTPError as exc:
        raise HTTPException(503, "GitHub 暂未响应，请重试") from exc
    if response.status_code not in accepted:
        if response.status_code in (401, 403, 404):
            raise HTTPException(403, "当前 GitHub 账号无仓库权限，或连接器授权已失效")
        if response.status_code in (409, 422):
            raise HTTPException(409, "GitHub 拒绝当前分支或 PR 操作，请刷新后核对")
        raise HTTPException(503, "GitHub 操作暂不可用")
    return response.json() if response.content else None


def access_repo(db, tenant: int, user: int, repository: str, *, write: bool = False) -> tuple[dict, str | None]:
    token = actor_token(db, tenant, user)
    if not token:
        raise HTTPException(403, "请先连接有此仓库访问权限的 GitHub 账号")
    repo = _request("GET", "/repos/" + repository, token)
    if str(repo.get("full_name", "")).casefold() != repository.casefold():
        raise HTTPException(409, "仓库地址已变化，请重新绑定")
    if write and (repo.get("permissions") or {}).get("push") is not True:
        raise HTTPException(403, "发布需要已连接且有仓库写权限的 GitHub 账号")
    return repo, token


def resolve_base(repository: str, branch: str, token: str | None) -> str:
    data = _request("GET", f"/repos/{repository}/branches/{quote(branch, safe='')}", token)
    sha = data.get("commit", {}).get("sha", "")
    if not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise HTTPException(503, "GitHub 未返回有效的基准提交")
    return sha


def fetch_archive(repository: str, sha: str, token: str | None) -> bytes:
    path = API + f"/repos/{repository}/zipball/{sha}"
    try:
        with httpx.Client(timeout=20.0, follow_redirects=False) as client:
            response = client.get(path, headers=_headers(token))
            target = urlsplit(response.headers.get("location", ""))
            if response.status_code != 302 or target.scheme != "https" or target.netloc != "codeload.github.com":
                raise HTTPException(503, "GitHub 未返回可用的仓库快照")
            total, chunks = 0, []
            with client.stream("GET", target.geturl()) as data:
                data.raise_for_status()
                for chunk in data.iter_bytes(chunk_size=256 * 1024):
                    total += len(chunk)
                    if total > MAX_ARCHIVE:
                        raise HTTPException(413, "仓库快照超过 32 MB，暂不能执行")
                    chunks.append(chunk)
            return b"".join(chunks)
    except httpx.HTTPError as exc:
        raise HTTPException(503, "仓库快照暂不可用") from exc


def publish_configured() -> bool:
    return bool(settings.COLLAB_REPO_GITHUB_APP_ID and settings.COLLAB_REPO_GITHUB_APP_KEY_FILE)


def _installation_token(repository: str, repo_id: int) -> str:
    if not publish_configured():
        raise HTTPException(503, "管理员尚未配置仓库发布 GitHub App")
    try:
        key = Path(settings.COLLAB_REPO_GITHUB_APP_KEY_FILE).read_text(encoding="utf-8")
        now = int(time.time())
        app_token = jwt.encode({"iat": now - 30, "exp": now + 480, "iss": settings.COLLAB_REPO_GITHUB_APP_ID}, key, algorithm="RS256")
    except Exception as exc:
        raise HTTPException(503, "GitHub App 凭据配置无效") from exc
    installation = _request("GET", f"/repos/{repository}/installation", app_token)["id"]
    result = _request("POST", f"/app/installations/{installation}/access_tokens", app_token, accepted=(201,), json={
        "repository_ids": [repo_id], "permissions": {"contents": "write", "pull_requests": "write"},
    })
    if not isinstance(result.get("token"), str) or not result["token"]:
        raise HTTPException(503, "GitHub 未返回仓库发布凭据")
    return result["token"]


def create_draft(job, repo_id: int, changes: list[dict], *, check_allowed) -> str:
    token = _installation_token(job.repository, repo_id)
    root = "/repos/" + job.repository
    head = "codex/collab-" + job.id
    owner = job.repository.partition("/")[0]
    prs = _request("GET", root + "/pulls", token, params={"state": "all", "head": owner + ":" + head, "base": job.branch, "per_page": 20})
    if not prs and resolve_base(job.repository, job.branch, token) != job.base_sha:
        raise HTTPException(409, "目标分支已变化，请重新运行仓库任务")
    check_allowed()
    tree_sha = _request("GET", root + "/git/commits/" + job.base_sha, token)["tree"]["sha"]
    entries = []
    for change in changes:
        content = change["content"]
        sha = None if content is None else _request("POST", root + "/git/blobs", token, accepted=(201,), json={
            "content": base64.b64encode(content.encode()).decode(), "encoding": "base64",
        })["sha"]
        entries.append({"path": change["path"], "mode": change["mode"], "type": "blob", "sha": sha})
    tree = _request("POST", root + "/git/trees", token, accepted=(201,), json={"base_tree": tree_sha, "tree": entries})["sha"]
    identity = {"name": "Enjiu Workbench", "email": "workbench@enjiu.invalid",
                "date": job.created_at.replace(tzinfo=timezone.utc).isoformat()}
    commit = _request("POST", root + "/git/commits", token, accepted=(201,), json={
        "message": "Enjiu collaboration job " + job.id, "tree": tree, "parents": [job.base_sha],
        "author": identity, "committer": identity,
    })["sha"]
    for pr in prs:
        if pr.get("head", {}).get("sha") == commit:
            return _pull_url(pr, job.repository)
    if prs:
        raise HTTPException(409, "已存在内容不同的 PR，无法重复发布")
    check_allowed()
    ref_path = root + "/git/ref/heads/" + quote(head, safe="/")
    try:
        reference = _request("GET", ref_path, token)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        reference = _request("POST", root + "/git/refs", token, accepted=(201,), json={
            "ref": "refs/heads/" + head, "sha": commit,
        })
    if reference.get("object", {}).get("sha") != commit:
        raise HTTPException(409, "任务分支已存在但内容不同")
    check_allowed()
    pr = _request("POST", root + "/pulls", token, accepted=(201,), json={
        "head": head, "base": job.branch, "draft": True,
        "title": "[Enjiu] 仓库协作任务 " + job.id[:8],
        "body": f"经共享项目成员确认发布。基准提交 `{job.base_sha}`，测试状态：{job.test_status}。",
    })
    return _pull_url(pr, job.repository)


def _pull_url(data: dict, repo: str) -> str:
    number = data.get("number")
    if type(number) is not int or number < 1:
        raise HTTPException(503, "GitHub 未返回有效的 PR 编号")
    return f"https://github.com/{repo}/pull/{number}"
