"""产教融合知识图谱：Schema 白名单与安全约束定义。

**严格按《知识图谱 Schema 设计规范》实现，不发明任何未定义的 Label /
Relationship。** 白名单同时承担三个职责：
1. Cypher 语句拼接的合法值校验（Neo4j 标签/关系类型不能参数化，必须拼接，
   白名单是唯一的防注入边界）；
2. ETL 与对齐层写入前的最后一道闸（不认识的类型直接拒绝写入）；
3. 前端可视化与查询接口的类型枚举来源。

租户隔离：所有节点与关系额外携带 `tenant_id` **属性**（不属于 Schema 规范
定义的实体类别，是平台级安全属性，跨租户过滤的依据）。
"""
from __future__ import annotations

# ── 静态本体层（只读标准，ETL 只允许 MATCH）───────────────────────────────

LABEL_INDUSTRY_STANDARD = "IndustryStandard"
LABEL_JOB_ROLE = "JobRole"
LABEL_REQUIRED_SKILL = "RequiredSkill"
# 语义对齐桥梁层
LABEL_SKILL_CONCEPT = "IndustrySkillConcept"

# ── 动态/半动态实例层（ETL 允许 MERGE/CREATE）────────────────────────────

LABEL_PROGRAM_MAJOR = "ProgramMajor"
LABEL_COURSE_INSTANCE = "CourseInstance"
LABEL_KNOWLEDGE_POINT = "KnowledgePoint"
LABEL_PRACTICUM_PROJECT = "PracticumProject"
LABEL_TOOL_TECHNOLOGY = "ToolTechnology"

# ── 学生与基线层 ──────────────────────────────────────────────────────────

LABEL_STUDENT = "Student"
LABEL_COMPETENCY_BASELINE = "CompetencyBaseline"

#: 全部合法 Label。ETL 的写锁规范以此为界：静态层四类只 MATCH，动态层六类才 MERGE
NODE_LABELS: tuple[str, ...] = (
    LABEL_INDUSTRY_STANDARD,
    LABEL_JOB_ROLE,
    LABEL_REQUIRED_SKILL,
    LABEL_SKILL_CONCEPT,
    LABEL_PROGRAM_MAJOR,
    LABEL_COURSE_INSTANCE,
    LABEL_KNOWLEDGE_POINT,
    LABEL_PRACTICUM_PROJECT,
    LABEL_TOOL_TECHNOLOGY,
    LABEL_STUDENT,
    LABEL_COMPETENCY_BASELINE,
)

#: 只读静态层（高并发写入下禁止对它们 MERGE/CREATE，杜绝死锁）
#: 方案 B 口径：权威标准（人社部 / 教育部 1+X 等）全平台共享一份，租户不自定义。
#: 静态层节点全局共享，读路径豁免租户隔离过滤（因仅含公开行业标准，无租户敏感信息）。
STATIC_LABELS: frozenset[str] = frozenset({
    LABEL_INDUSTRY_STANDARD, LABEL_JOB_ROLE, LABEL_REQUIRED_SKILL, LABEL_SKILL_CONCEPT,
})

# ── 关系定义 ──────────────────────────────────────────────────────────────

REL_CURRENT_COMPETENCY = "CURRENT_COMPETENCY"
REL_HAS_ENROLLMENT = "HAS_ENROLLMENT"
REL_HAS_COURSE = "HAS_COURSE"
REL_CONTAINS = "CONTAINS"
REL_PRACTICED_BY = "PRACTICED_BY"
REL_USES = "USES"
REL_RESOLVED_TO = "RESOLVED_TO"
REL_ALIGNS_WITH = "ALIGNS_WITH"
REL_MANDATES = "MANDATES"
REL_QUALIFIES = "QUALIFIES"
REL_PREREQUISITE_OF = "PREREQUISITE_OF"
# 技能级对齐：连接技能与其直接考察的概念，使差距分析不必按整个标准取概念
REL_REQUIRES_CONCEPT = "REQUIRES_CONCEPT"

RELATIONSHIP_TYPES: tuple[str, ...] = (
    REL_CURRENT_COMPETENCY,
    REL_HAS_ENROLLMENT,
    REL_HAS_COURSE,
    REL_CONTAINS,
    REL_PRACTICED_BY,
    REL_USES,
    REL_RESOLVED_TO,
    REL_ALIGNS_WITH,
    REL_MANDATES,
    REL_QUALIFIES,
    REL_PREREQUISITE_OF,
    REL_REQUIRES_CONCEPT,
)

#: 只读静态层内部关系（平台级 + 租户自定义，按租户过滤）
STATIC_RELATIONSHIPS: frozenset[str] = frozenset({
    REL_MANDATES, REL_QUALIFIES, REL_ALIGNS_WITH, REL_REQUIRES_CONCEPT,
})

# ── 合法 Cypher 标识符（标签/关系类型拼接前的字符级校验）─────────────────

_CYPHER_IDENTIFIER = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789")


def safe_label(label: str) -> str:
    """Label 白名单 + 字符校验（拼 Cypher 前必须过这里）。"""
    if label not in NODE_LABELS or not set(label) <= _CYPHER_IDENTIFIER:
        raise ValueError(f"非法节点 Label（不在 Schema 白名单）：{label!r}")
    return label


def safe_relationship(rel: str) -> str:
    """关系类型白名单 + 字符校验。"""
    if rel not in RELATIONSHIP_TYPES or not set(rel) <= _CYPHER_IDENTIFIER:
        raise ValueError(f"非法 Relationship（不在 Schema 白名单）：{rel!r}")
    return rel


# ── 约束与索引（模块 1：初始化时逐条执行，幂等）───────────────────────────

def constraint_statements() -> list[tuple[str, str]]:
    """返回 [(kind, cypher)]：所有节点的 id 唯一约束 + name 索引。

    kind: "unique_id" / "name_index"，用于日志展示与逐条失败隔离。
    """
    statements: list[tuple[str, str]] = []
    for label in NODE_LABELS:
        # 兼容 Neo4j 4.x/5.x：IF NOT EXISTS 两者都认
        statements.append((
            "unique_id",
            f"CREATE CONSTRAINT IF NOT EXISTS FOR (n:{label}) "
            f"REQUIRE n.id IS UNIQUE",
        ))
    # 高频检索属性 name 的索引（静态层四类 + 课程/知识点）
    for label in (
        LABEL_INDUSTRY_STANDARD, LABEL_JOB_ROLE, LABEL_REQUIRED_SKILL,
        LABEL_SKILL_CONCEPT, LABEL_COURSE_INSTANCE, LABEL_KNOWLEDGE_POINT,
    ):
        statements.append((
            "name_index",
            f"CREATE INDEX IF NOT EXISTS FOR (n:{label}) ON (n.name)",
        ))
    # 租户隔离检索路径：静态层按租户过滤时的复合索引
    for label in (LABEL_SKILL_CONCEPT, LABEL_JOB_ROLE):
        statements.append((
            "tenant_index",
            f"CREATE INDEX IF NOT EXISTS FOR (n:{label}) ON (n.tenant_id)",
        ))
    return statements
