"""Add expert bundled skill drafts and backfill existing expert packages."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import zipfile

import sqlalchemy as sa
from alembic import op

from app.models.school_market import SchoolMarketBundledSkill

revision = "0118_school_market_bundled_skills"
down_revision = "0117_school_market"
branch_labels = None
depends_on = None


def _canonical_zip(files: dict[str, bytes]) -> bytes:
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, files[name])
    return target.getvalue()


def _backfill(bind) -> None:
    rows = bind.execute(sa.text(
        "SELECT slug, package FROM school_market_drafts WHERE kind='expert' AND package IS NOT NULL"
    )).fetchall()
    for slug, raw in rows:
        if not raw:
            continue
        try:
            data = bytes(raw)
            files: dict[str, bytes] = {}
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                for member in archive:
                    if not member.isfile():
                        continue
                    name = member.name.replace("\\", "/")
                    while name.startswith("./"):
                        name = name[2:]
                    handle = archive.extractfile(member)
                    if handle:
                        files[name] = handle.read()
            plugin = json.loads(files.get("plugin.json", b"{}").decode("utf-8"))
            skills = plugin.get("skills") or []
            for item in skills:
                if not isinstance(item, (str, dict)):
                    continue
                skill_id = item if isinstance(item, str) else item.get("id")
                if not isinstance(skill_id, str) or not skill_id:
                    continue
                prefix = f"skills/{skill_id}/"
                skill_files: dict[str, bytes] = {}
                for path, content in files.items():
                    if path == prefix + "SKILL.md":
                        skill_files["SKILL.md"] = content
                    elif path == prefix + "actions.json":
                        skill_files["actions.json"] = content
                    elif path.startswith(prefix + "resources/"):
                        skill_files["resources/" + path[len(prefix + "resources/"):]] = content
                if "SKILL.md" not in skill_files:
                    continue
                content = _canonical_zip(skill_files)
                meta = item if isinstance(item, dict) else {}
                name = meta.get("name") or skill_id
                version = meta.get("version") or "1"
                tools = meta.get("tools") if isinstance(meta.get("tools"), list) else []
                bind.execute(sa.text(
                    "INSERT IGNORE INTO school_market_bundled_skills"
                    "(slug, skill_id, name, version, tools, content, digest) "
                    "VALUES (:slug, :skill_id, :name, :version, :tools, :content, :digest)"
                ), {
                    "slug": slug, "skill_id": skill_id, "name": str(name)[:120],
                    "version": str(version)[:32], "tools": json.dumps(tools, ensure_ascii=False),
                    "content": content, "digest": hashlib.sha256(content).hexdigest(),
                })
        except Exception:
            continue


def upgrade():
    SchoolMarketBundledSkill.__table__.create(op.get_bind())
    _backfill(op.get_bind())


def downgrade():
    op.drop_table("school_market_bundled_skills")
