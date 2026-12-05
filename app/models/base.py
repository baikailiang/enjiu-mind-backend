"""
集中导入所有 ORM 模型，方便 Alembic 自动发现 metadata。
"""
from app.db.base_class import Base  # noqa: F401
from app.models.user import User  # noqa: F401
from app.models.desktop_media import DesktopMediaJob  # noqa: F401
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
from app.models.url_source import UrlPage, UrlSource  # noqa: F401
from app.models.workflow import (  # noqa: F401
    WfNodeExecution,
    WfNodeExecutionLog,
    WfTenant,
    WfTenantMember,
    WfWorkflow,
    WfWorkflowRun,
    WfWorkflowVersion,
)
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
from app.models.workflow_input_asset import WfInputAsset  # noqa: F401
from app.models.workflow_app import WfWorkflowApp  # noqa: F401
from app.models.app_channel import (  # noqa: F401
    WfAppChannel,
    WfAppChannelMessage,
)
from app.models.dingtalk_channel import (  # noqa: F401
    WfAppDingTalkChannel,
    WfDingTalkMessage,
)
from app.models.feishu_channel import (  # noqa: F401
    WfAppFeishuChannel,
    WfFeishuMessage,
)
from app.models.workflow_conversation import (  # noqa: F401
    WfAppConversation,
    WfAppConversationTurn,
)
from app.models.workflow_copilot import (  # noqa: F401
    WfCopilotEvent,
    WfCopilotMessage,
    WfCopilotSession,
    WfCopilotTurn,
)
