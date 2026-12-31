"""
集中导入所有 ORM 模型，方便 Alembic 自动发现 metadata。
"""
from app.db.base_class import Base  # noqa: F401
from app.models.user import User  # noqa: F401
from app.models.desktop_media import DesktopMediaJob  # noqa: F401
from app.models.desktop_session import DesktopSession  # noqa: F401
from app.models.knowledge import KnowledgeBase  # noqa: F401
from app.models.import_task import KnowledgeImportTask  # noqa: F401
from app.models.knowledge_chunk import KnowledgeChunk  # noqa: F401
from app.models.document_map import KnowledgeDocumentMap  # noqa: F401
from app.models.capture import KbCapture, UserCaptureSettings  # noqa: F401
from app.models.knowledge_topic import (  # noqa: F401
    KnowledgeTopic,
    KnowledgeTopicDocument,
    KnowledgeTopicJob,
)
from app.models.agent_engine import AgentEngineInstance  # noqa: F401
from app.models.agent_task import (  # noqa: F401
    AgentTask,
    AgentTaskArtifact,
    AgentTaskAttachment,
    AgentTaskAttachmentLink,
    AgentTaskEvent,
)
from app.models.collab import CollabHandoff, CollabMember, CollabProject, CollabProjectFile, CollabRepoJob, CollabThread  # noqa: F401
from app.models.library_team import LibraryTeam, LibraryTeamFile, LibraryTeamFolder, LibraryTeamMember  # noqa: F401
from app.models.agent_task_governance import (  # noqa: F401
    AgentTaskAuditLog,
    AgentTaskQuotaPolicy,
    AgentTaskUsageDaily,
)
from app.models.knowledge_folder import KnowledgeFolder  # noqa: F401
from app.models.knowledge_category import KnowledgeCategory  # noqa: F401
from app.models.knowledge_plaza import (  # noqa: F401
    KnowledgePlazaAudit,
    KnowledgePlazaAuthorFollow,
    KnowledgePlazaComment,
    KnowledgePlazaDocStat,
    KnowledgePlazaEntry,
    KnowledgePlazaFollow,
    KnowledgePlazaReaction,
    KnowledgePlazaView,
)
from app.models.ai_model import AiModel  # noqa: F401
from app.models.ai_model_access import (  # noqa: F401
    ModelTenantAccess,
    ModelTestResult,
)
from app.models.school_model_sync import SchoolModelSyncState  # noqa: F401
from app.models.model_role_grant import ModelRoleGrant  # noqa: F401
from app.models.school_connector import (  # noqa: F401
    SchoolConnector,
    SchoolConnectorRoleGrant,
)
from app.models.school_expert import (  # noqa: F401
    SchoolExpert,
    SchoolExpertRoleGrant,
)
from app.models.school_market import SchoolMarketBundledSkill, SchoolMarketDraft, SchoolMarketEnterpriseUpload, SchoolMarketRelease, SchoolMarketRole  # noqa: F401
from app.models.school_library import SchoolLibraryMaterial  # noqa: F401
from app.models.school_audit import SchoolAuditLog  # noqa: F401
from app.models.school_skill import (  # noqa: F401
    SchoolSkillRoleGrant,
    SchoolSkillVersion,
)
from app.models.url_source import UrlPage, UrlSource  # noqa: F401
from app.models.tenant import OrgUnit, Tenant, TenantMember, UserOrgUnit  # noqa: F401
from app.models.kg_alignment import KgAlignmentCandidate  # noqa: F401
from app.models.kg_ontology import (  # noqa: F401
    KgConceptStandardLink,
    KgIndustryStandard,
    KgJobRole,
    KgMajorCategory,
    KgOntologyRelease,
    KgRequiredSkill,
    KgSkillConcept,
    KgSkillConceptLink,
    KgSkillRoleLink,
)
from app.models.mcp import McpServer, RegisteredTool  # noqa: F401
from app.models.skill_pack import SkillPack, SkillPackFile, SkillPackImport  # noqa: F401
from app.models.plugin_market import PluginCatalogSnapshot, PluginInstallation  # noqa: F401
from app.models.desktop_connector import DesktopConnectorBinding, DesktopConnectorAttempt  # noqa: F401
from app.models.expert_market import (  # noqa: F401
    ExpertMarketEntitlement,
    ExpertMarketInstall,
    ExpertMarketItem,
    ExpertMarketRecommendation,
    ExpertMarketVersion,
    ExpertShareCode,
)
from app.models.skill_market import (  # noqa: F401
    SkillMarketInstall,
    SkillMarketItem,
    SkillMarketVersion,
)
from app.models.connector_market import (  # noqa: F401
    ConnectorMarketInstall,
    ConnectorMarketItem,
    ConnectorMarketVersion,
    ConnectorOAuthAttempt,
    ConnectorOAuthBinding,
)
from app.models.security_policy import SecurityPolicy, SecurityPolicyAudit  # noqa: F401
from app.models.rag_chat import RagConversation, RagMessage  # noqa: F401
