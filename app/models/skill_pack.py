"""
技能包（Skill Packs）ORM 模型。

技能包 = 一个符合 **Agent Skills 开放标准**的目录（`SKILL.md` + 可选
`scripts/` `references/` `assets/`）。设计要点（见 docs/skill-pack-design.md）：

- **文件为正本，数据库只做索引**：包本体存对象存储（MinIO/S3），这里只存
  元数据 + 存储指针；
- 自建与导入**同构**（自建也产出标准 `SKILL.md` 包）；
- 脚本**默认关**，管理员按技能逐个开（`scripts_enabled`）；
- 不做跨租户共享：一切按 `tenant_id` 收口。

沿用项目约定：不开 DDL 外键（逻辑外键）、`tenant_id` 可空带索引。
⚠️ MySQL 8 下 **TEXT 列不写 server_default**（严格模式会拒绝），默认值交给 ORM 的 `default=`。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

#: 来源：内置 / 上传 zip / git / 市场 / 界面自建
SKILL_SOURCE_VALUES = ("builtin", "zip", "git", "market", "authored")

#: 状态：待启用 / 已启用 / 已停用
SKILL_STATUS_PENDING = "pending"
SKILL_STATUS_ENABLED = "enabled"
SKILL_STATUS_DISABLED = "disabled"
SKILL_STATUS_VALUES = (SKILL_STATUS_PENDING, SKILL_STATUS_ENABLED, SKILL_STATUS_DISABLED)

#: 包内文件分类（列表页据此标黄"带脚本"）
SKILL_FILE_KIND_SKILL_MD = "skill_md"
SKILL_FILE_KIND_SCRIPT = "script"
SKILL_FILE_KIND_REFERENCE = "reference"
SKILL_FILE_KIND_ASSET = "asset"
SKILL_FILE_KIND_OTHER = "other"

#: 导入结果
SKILL_IMPORT_OK = "ok"
SKILL_IMPORT_REJECTED = "rejected"
SKILL_IMPORT_FAILED = "failed"

#: 对象存储 key 前缀：tenants/{tenant}/skill_packs/{pack_id}/
SKILL_STORAGE_ROOT = "skill_packs"


class SkillPack(Base):
    """一个技能包（元数据 + 存储指针；文件本体在对象存储）。"""

    __tablename__ = "skill_packs"
    __table_args__ = (
        # 同租户内 技能包名 唯一（= 包目录名，也是 Skill 的唯一标识）
        UniqueConstraint("tenant_id", "name", name="uq_skill_pack_tenant_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户；空表示默认租户"
    )
    name: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="技能包名（= SKILL.md 的 name = 包目录名，同租户唯一）"
    )
    display_name: Mapped[str] = mapped_column(
        String(100), nullable=False, default="", comment="界面显示名（可中文）"
    )
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", comment="取自 SKILL.md 的 description（≤1024）"
    )
    version: Mapped[str] = mapped_column(
        String(32), nullable=False, default="1.0.0", comment="版本号（标准未定义，由平台补充）"
    )
    source_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="zip", comment="builtin/zip/git/market/authored"
    )
    source_url: Mapped[Optional[str]] = mapped_column(
        String(500), nullable=True, comment="git 地址或市场来源，便于「检查更新」"
    )
    storage_prefix: Mapped[Optional[str]] = mapped_column(
        String(500), nullable=True, comment="对象存储里的 key 前缀"
    )
    license: Mapped[Optional[str]] = mapped_column(
        String(500), nullable=True, comment="SKILL.md 的 license，原样保留"
    )
    compatibility: Mapped[Optional[str]] = mapped_column(
        String(500), nullable=True, comment="SKILL.md 的 compatibility，原样保留"
    )
    metadata_json: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}", comment="frontmatter 的 metadata，原样 JSON"
    )
    allowed_tools: Mapped[str] = mapped_column(
        Text, nullable=False, default="", comment="allowed-tools 原样保留（空格分隔）"
    )
    scripts_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False,
        comment="脚本开关：默认关，管理员按技能逐个开（决策②的落点）",
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=SKILL_STATUS_PENDING,
        comment="pending（待启用）/enabled/disabled",
    )
    script_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="包内脚本数（列表页「带脚本」黄标）"
    )
    file_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="包内文件总数"
    )
    owner_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="导入人 / 创建人"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False, comment="更新时间"
    )

    def __repr__(self) -> str:
        return f"<SkillPack id={self.id} name={self.name!r} status={self.status}>"


class SkillPackFile(Base):
    """技能包内的单个文件（清单 + 扫描结果）。"""

    __tablename__ = "skill_pack_files"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    pack_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True, comment="所属技能包")
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户"
    )
    path: Mapped[str] = mapped_column(String(500), nullable=False, comment="包内相对路径")
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="字节数")
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default=SKILL_FILE_KIND_OTHER,
        comment="skill_md/script/reference/asset/other",
    )
    risk_flags: Mapped[str] = mapped_column(
        Text, nullable=False, default="[]", comment="扫描出的风险标记，JSON 数组"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )

    def __repr__(self) -> str:
        return f"<SkillPackFile {self.path!r} kind={self.kind}>"


class SkillPackImport(Base):
    """一次导入的审计记录。"""

    __tablename__ = "skill_pack_imports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    pack_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="成功时对应技能包；失败为空"
    )
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户"
    )
    source_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="zip", comment="zip/git/market/authored"
    )
    source_ref: Mapped[Optional[str]] = mapped_column(
        String(500), nullable=True, comment="来源地址（zip 文件名 / git url / 市场 owner/repo）"
    )
    operator_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="操作人"
    )
    result: Mapped[str] = mapped_column(
        String(16), nullable=False, default=SKILL_IMPORT_OK, comment="ok/rejected/failed"
    )
    message: Mapped[str] = mapped_column(Text, nullable=False, default="", comment="校验/扫描/失败说明")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )

    def __repr__(self) -> str:
        return f"<SkillPackImport id={self.id} source={self.source_type} result={self.result}>"
