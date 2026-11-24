"""
知识库服务层。
"""
from datetime import date, datetime, time, timedelta
from typing import NamedTuple, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.import_task import (
    IMPORT_STATUS_FAILED,
    IMPORT_STATUS_SUCCESS,
    IMPORT_STATUS_UNFINISHED,
    KnowledgeImportTask,
    TASK_TYPE_REINDEX,
)
from app.models.knowledge import KnowledgeBase
from app.schemas.knowledge import KnowledgeBaseCreate, KnowledgeBaseUpdate
from app.services import ai_model_service

# 概览趋势图的窗口长度（天）
TREND_DAYS = 14


def get_by_id(db: Session, kb_id: int) -> Optional[KnowledgeBase]:
    return db.scalar(
        select(KnowledgeBase).where(
            KnowledgeBase.id == kb_id,
            KnowledgeBase.is_deleted == False,
        )
    )


def get_by_name(
    db: Session,
    name: str,
    *,
    exclude_id: Optional[int] = None,
    tenant_id: Optional[int] = None,
) -> Optional[KnowledgeBase]:
    """按名称查找未删除的知识库，用于重名校验。

    `exclude_id` 给编辑场景用：改别的字段时不该被自己的名字挡住。

    `tenant_id` 给了就把查重范围收窄到**本租户**：知识库名只在组织内唯一，
    不该跨组织。以前不带租户，admin 建一个与他租户同名的库会被 409 挡住
    （跨租户无法重名），还能靠「这个名字被占用没有」反推别的组织是否存在
    某名字的库 —— 一次跨租户存在性枚举。

    NULL 归属的处理与 `kb_read_conditions` 保持一致：`tenant_id` 为空的行
    （存量库没回填）算作**所有租户都可见**，因此也纳入查重。取舍是：宁可把
    一条无主旧库算进来，也不因为漏判让本租户内出现重名（查重失败方向要朝
    「挡住重复」走）。

    大小写敏感性跟随 MySQL 的排序规则（默认 *_ci 即不区分大小写）；
    名称本身已在 schema 层去过首尾空白。
    """
    stmt = select(KnowledgeBase).where(
        KnowledgeBase.name == name,
        KnowledgeBase.is_deleted == False,
    )
    if tenant_id is not None:
        stmt = stmt.where(
            or_(
                KnowledgeBase.tenant_id == tenant_id,
                KnowledgeBase.tenant_id.is_(None),
            )
        )
    if exclude_id is not None:
        stmt = stmt.where(KnowledgeBase.id != exclude_id)
    return db.scalar(stmt)


def list_knowledge_bases(
    db: Session,
    *,
    keyword: Optional[str] = None,
    category: Optional[str] = None,
    category_ids: Optional[list[int]] = None,
    uncategorized: bool = False,
    page: int = 1,
    page_size: int = 20,
    sort: str = "updated",
    extra_conditions: Optional[list] = None,
) -> tuple[list[KnowledgeBase], int]:
    """extra_conditions 是权限过滤条件（permission_context.kb_read_conditions）；
    None 时不过滤（内部维护场景），保持旧调用兼容。

    sort 支持 updated（默认，最近更新）/ name（名称）/ docs（文档数倒序）。
    文档数必须按「已成功入库的导入任务」现算：knowledge_bases.doc_count 列恒为 0，
    不能拿它排序。
    """
    stmt = select(KnowledgeBase).where(KnowledgeBase.is_deleted == False)
    for condition in extra_conditions or []:
        stmt = stmt.where(condition)
    if keyword:
        pattern = f"%{keyword}%"
        stmt = stmt.where(
            KnowledgeBase.name.ilike(pattern) | KnowledgeBase.description.ilike(pattern)
        )
    if category and category.strip():
        stmt = stmt.where(KnowledgeBase.category == category.strip())
    if uncategorized:
        stmt = stmt.where(KnowledgeBase.category_id.is_(None))
    elif category_ids:
        stmt = stmt.where(KnowledgeBase.category_id.in_(category_ids))
    total: int = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0

    if sort == "name":
        stmt = stmt.order_by(KnowledgeBase.name.asc(), KnowledgeBase.id.asc())
    elif sort == "docs":
        doc_count_sq = (
            select(func.count())
            .select_from(KnowledgeImportTask)
            .where(
                KnowledgeImportTask.kb_id == KnowledgeBase.id,
                KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
                or_(
                    KnowledgeImportTask.url_source_id.is_(None),
                    KnowledgeImportTask.file_size > 0,
                ),
            )
            .correlate(KnowledgeBase)
            .scalar_subquery()
        )
        stmt = stmt.order_by(doc_count_sq.desc(), KnowledgeBase.updated_at.desc())
    else:
        stmt = stmt.order_by(KnowledgeBase.updated_at.desc())

    items = db.scalars(
        stmt.offset((page - 1) * page_size).limit(page_size)
    ).all()
    return list(items), total


# knowledge_bases.doc_count 这一列从建表起就没有任何写入方，恒为 0，
# 文档数量的真实来源是「成功入库的导入任务」。下面两个函数都以导入任务表为准，
# 放在本模块是因为它们产出的是知识库维度的统计量。


def count_docs_by_kb(db: Session, kb_ids: list[int]) -> dict[int, int]:
    """批量统计若干知识库各自已成功入库的文档数。"""
    if not kb_ids:
        return {}
    document_task = or_(
        KnowledgeImportTask.url_source_id.is_(None),
        KnowledgeImportTask.file_size > 0,
    )
    rows = db.execute(
        select(KnowledgeImportTask.kb_id, func.count())
        .where(
            KnowledgeImportTask.kb_id.in_(kb_ids),
            KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
            document_task,
        )
        .group_by(KnowledgeImportTask.kb_id)
    ).all()
    return {kb_id: count for kb_id, count in rows}


class KnowledgeStats(NamedTuple):
    kb_total: int
    doc_total: int
    doc_today: int
    total_size: int
    last_updated_at: Optional[datetime]
    doc_trend: list[tuple[str, int]]


def _daily_counts(db: Session, filters: tuple, window_start: datetime) -> dict[str, int]:
    """按天分组统计导入量，返回 {YYYY-MM-DD: 条数}（只含有数据的日期）。"""
    day = func.date(KnowledgeImportTask.created_at)
    rows = db.execute(
        select(day, func.count())
        .select_from(KnowledgeImportTask)
        .where(*filters, KnowledgeImportTask.created_at >= window_start)
        .group_by(day)
    ).all()
    return {str(d): c for d, c in rows}


def _zero_filled_trend(
    counts: dict[str, int], today: date, trend_days: int
) -> list[tuple[str, int]]:
    """把分组结果摊平成连续 trend_days 天，缺失的日期补 0，按日期升序。"""
    return [
        (iso, counts.get(iso, 0))
        for iso in (
            (today - timedelta(days=offset)).isoformat()
            for offset in range(trend_days - 1, -1, -1)
        )
    ]


def get_stats(
    db: Session,
    *,
    trend_days: int = TREND_DAYS,
    extra_conditions: Optional[list] = None,
) -> KnowledgeStats:
    """知识库概览统计，覆盖全量数据（不受列表分页影响）。

    extra_conditions 是权限过滤条件（钥匙包）：传入时统计范围与列表同口径，
    不传时为全平台口径（内部维护场景），保持旧调用兼容。

    文档相关的口径统一为「成功入库」：pending/processing/failed 的导入任务
    还没有真正进库，不计入总数，否则概览会比知识库里实际能检索到的内容更多。
    """
    live_filters = [KnowledgeBase.is_deleted == False, *(extra_conditions or [])]
    live_kb_ids = select(KnowledgeBase.id).where(*live_filters)

    kb_total: int = db.scalar(
        select(func.count()).select_from(KnowledgeBase).where(*live_filters)
    ) or 0
    # 故意不过滤 is_deleted：删除是软删，那一行的 updated_at 会被 onupdate 刷成删除时刻，
    # 所以「最近更新」把新建、编辑、删除都算进去。若只看未删除的行，删掉最新的那个库
    # 反而会让这个时间往回跳。
    last_updated_stmt = select(func.max(KnowledgeBase.updated_at))
    if extra_conditions:
        last_updated_stmt = last_updated_stmt.where(*extra_conditions)
    last_updated_at: Optional[datetime] = db.scalar(last_updated_stmt)

    # 上传/导入文档也是知识库的实际变更：知识库行只在建库/改名/改配置时刷新
    # updated_at，如果不把导入任务算进来，今天刚上传过文档的知识库仍会显示
    # 「昨天 / 几天前」。只取未删除知识库下的任务，避免已删库的残留任务影响。
    last_task_updated = db.scalar(
        select(func.max(KnowledgeImportTask.updated_at)).where(
            KnowledgeImportTask.kb_id.in_(live_kb_ids)
        )
    )
    if last_task_updated is not None and (
        last_updated_at is None or last_task_updated > last_updated_at
    ):
        last_updated_at = last_task_updated

    # 已删除知识库下的文档不该出现在概览里
    document_task = or_(
        KnowledgeImportTask.url_source_id.is_(None),
        KnowledgeImportTask.file_size > 0,
    )
    doc_filters = (
        KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
        KnowledgeImportTask.kb_id.in_(live_kb_ids),
        document_task,
    )
    doc_count = select(func.count()).select_from(KnowledgeImportTask)

    doc_total: int = db.scalar(doc_count.where(*doc_filters)) or 0
    total_size: int = db.scalar(
        select(func.coalesce(func.sum(KnowledgeImportTask.file_size), 0)).where(
            *doc_filters
        )
    ) or 0

    today = date.today()
    today_start = datetime.combine(today, time.min)
    doc_today: int = db.scalar(
        doc_count.where(*doc_filters, KnowledgeImportTask.created_at >= today_start)
    ) or 0

    # 趋势窗口：含今天在内的最近 trend_days 天，缺失的日期补 0
    window_start = datetime.combine(today - timedelta(days=trend_days - 1), time.min)
    doc_trend = _zero_filled_trend(
        _daily_counts(db, doc_filters, window_start), today, trend_days
    )

    return KnowledgeStats(
        kb_total=kb_total,
        doc_total=doc_total,
        doc_today=doc_today,
        total_size=total_size,
        last_updated_at=last_updated_at,
        doc_trend=doc_trend,
    )


class KnowledgeDocStats(NamedTuple):
    doc_total: int
    doc_today: int
    importing: int
    failed: int
    total_size: int
    last_imported_at: Optional[datetime]
    last_task_at: Optional[datetime]
    doc_trend: list[tuple[str, int]]


def get_doc_stats(
    db: Session, kb_id: int, *, trend_days: int = TREND_DAYS
) -> KnowledgeDocStats:
    """单个知识库的文档统计汇总。

    口径与全局概览一致：`doc_total` / `doc_today` / 趋势只算成功入库的文档，
    进行中和失败的另外单列，这样「已入库多少」和「还有多少没进来」不会混在一个数里。
    """
    in_kb = KnowledgeImportTask.kb_id == kb_id
    success = (
        in_kb,
        KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
        or_(KnowledgeImportTask.url_source_id.is_(None), KnowledgeImportTask.file_size > 0),
    )
    count = select(func.count()).select_from(KnowledgeImportTask)

    doc_total: int = db.scalar(count.where(*success)) or 0

    today = date.today()
    today_start = datetime.combine(today, time.min)
    doc_today: int = db.scalar(
        count.where(*success, KnowledgeImportTask.created_at >= today_start)
    ) or 0

    importing: int = db.scalar(
        count.where(in_kb, KnowledgeImportTask.status.in_(IMPORT_STATUS_UNFINISHED))
    ) or 0
    failed: int = db.scalar(
        count.where(in_kb, KnowledgeImportTask.status == IMPORT_STATUS_FAILED)
    ) or 0

    total_size: int = db.scalar(
        select(func.coalesce(func.sum(KnowledgeImportTask.file_size), 0)).where(*success)
    ) or 0
    # 早期数据可能没写 finished_at，退回 created_at 兜底
    last_imported_at: Optional[datetime] = db.scalar(
        select(
            func.max(
                func.coalesce(
                    KnowledgeImportTask.finished_at, KnowledgeImportTask.created_at
                )
            )
        ).where(*success)
    )

    window_start = datetime.combine(today - timedelta(days=trend_days - 1), time.min)
    doc_trend = _zero_filled_trend(
        _daily_counts(db, success, window_start), today, trend_days
    )

    # 任意状态的最新一次任务变动。提交导入、开始解析、成功、失败都会刷 updated_at，
    # 详情页的「最近更新」要能反映这些动作——只看知识库行的 updated_at 是不动的。
    last_task_at: Optional[datetime] = db.scalar(
        select(
            func.max(
                func.coalesce(
                    KnowledgeImportTask.updated_at, KnowledgeImportTask.created_at
                )
            )
        ).where(in_kb)
    )

    return KnowledgeDocStats(
        doc_total=doc_total,
        doc_today=doc_today,
        importing=importing,
        failed=failed,
        total_size=total_size,
        last_imported_at=last_imported_at,
        last_task_at=last_task_at,
        doc_trend=doc_trend,
    )


def _validate_embedding_model(
    db: Session,
    model_id: Optional[int],
    *,
    tenant_id: Optional[int] = None,
    required: bool = False,
) -> None:
    """知识库配置的向量模型必须是**本租户可用的、启用中的**向量模型。

    校验放在服务层而不是接口层：创建和编辑两条路径共用同一条规则。
    创建时向量模型是必选项（required=True，不选不能建库）；编辑路径
    model_id 为 None 表示「显式清除本库配置、回退模型中心默认」，放行。

    `tenant_id` 必须传真实租户：模型是组织私有资源，不传就等于放行任意
    id —— 建库时逐个试 id 就能绑上别的组织登记的向量模型（连同对方的
    接口地址与密钥）去入库。
    """
    if model_id is None:
        if required:
            raise ai_model_service.ModelValidationError(
                "请选择向量模型：知识库必须绑定一个向量模型"
            )
        return
    ai_model_service.get_valid_embedding_model(db, model_id, tenant_id=tenant_id)


def create(
    db: Session, kb_in: KnowledgeBaseCreate, *, tenant_id: Optional[int] = None
) -> KnowledgeBase:
    _validate_embedding_model(
        db, kb_in.embedding_model_id, tenant_id=tenant_id, required=True
    )
    kb = KnowledgeBase(
        name=kb_in.name,
        description=kb_in.description,
        category=(kb_in.category or "").strip() or None,
        scene=kb_in.scene or "general",
        icon=kb_in.icon,
        embedding_model_id=kb_in.embedding_model_id,
    )
    db.add(kb)
    db.commit()
    db.refresh(kb)
    return kb


def update(db: Session, db_kb: KnowledgeBase, kb_in: KnowledgeBaseUpdate) -> KnowledgeBase:
    """更新名称/描述/图标。updated_at 由 onupdate 自动刷新。

    embedding_model_id 只在请求里带了才动：显式 null 表示清除本库配置、
    回退到模型中心的默认向量模型，不带表示维持原状。

    向量模型的归属校验用**知识库自己的** tenant_id，不取调用方的 —— 编辑路径
    上两个值本来就该一致，用库上的那份更稳（这个字段是资源的属性，不该随
    谁来调它而变）。
    """
    _validate_embedding_model(
        db, kb_in.embedding_model_id, tenant_id=getattr(db_kb, "tenant_id", None)
    )
    db_kb.name = kb_in.name
    db_kb.description = kb_in.description
    db_kb.category = (kb_in.category or "").strip() or None
    db_kb.icon = kb_in.icon
    if "embedding_model_id" in kb_in.model_fields_set:
        db_kb.embedding_model_id = kb_in.embedding_model_id
    # 可见范围**不在这里更新**：它只在建库时确定、之后不可修改。见
    # KnowledgeBaseUpdate 的说明（权限标签是导入时的快照，改窄收不回已入库内容）。
    db.commit()
    db.refresh(db_kb)
    return db_kb



def delete(db: Session, db_kb: KnowledgeBase) -> None:
    db_kb.is_deleted = True
    db_kb.deleted_at = func.now()
    db.commit()


def needs_reindex_after_update(
    db: Session, db_kb: KnowledgeBase, *, previous_model_id: Optional[int]
) -> bool:
    """改绑向量模型后是否建议重建索引（供编辑接口回填 `needs_reindex`）。

    判据：**库内有已成功导入的文档** 且 **向量模型发生了变化**。

    维度是否相同不重要 —— 同维度换模型（如智谱 ↔ 百炼各自的 1024 档）向量空间也变了，
    检索会**静默**给出无意义的结果，比异维度那种「旧文档直接搜不到」更难发现。

    调用方必须在 `update` **之前**把旧的 `embedding_model_id` 记下来传进来：
    update 之后 ORM 对象上已经是新值了。
    """
    if previous_model_id == db_kb.embedding_model_id:
        return False
    has_docs = db.scalar(
        select(func.count())
        .select_from(KnowledgeImportTask)
        .where(
            KnowledgeImportTask.kb_id == db_kb.id,
            KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
            KnowledgeImportTask.task_type != TASK_TYPE_REINDEX,
        )
    )
    return bool(has_docs)
