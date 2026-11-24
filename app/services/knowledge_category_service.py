"""知识库分类目录：树形增删改查与文档归属。"""
from __future__ import annotations

from typing import Iterable, Optional

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.knowledge import KnowledgeBase
from app.models.knowledge_category import KnowledgeCategory


class CategoryError(Exception):
    def __init__(self, message: str, *, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def list_categories(db: Session, tenant_id: int) -> list[KnowledgeCategory]:
    return list(
        db.scalars(
            select(KnowledgeCategory)
            .where(KnowledgeCategory.tenant_id == tenant_id)
            .order_by(KnowledgeCategory.sort_order.asc(), KnowledgeCategory.id.asc())
        ).all()
    )


def kb_counts(db: Session, tenant_id: int) -> dict[int, int]:
    """每个分类的知识库数量，**含所有子分类**。

    目录页上父分类是个可点的入口，点进去就能看到子分类里的库；只算直接归属
    会让父分类明明有内容却显示 0，和点进去的列表对不上。
    """
    rows = db.execute(
        select(KnowledgeBase.category_id, func.count())
        .where(
            KnowledgeBase.tenant_id == tenant_id,
            KnowledgeBase.is_deleted.is_(False),
            KnowledgeBase.category_id.is_not(None),
        )
        .group_by(KnowledgeBase.category_id)
    ).all()
    direct = {
        int(category_id): int(count) for category_id, count in rows if category_id
    }

    children: dict[Optional[int], list[int]] = {}
    all_rows = list_categories(db, tenant_id)
    for row in all_rows:
        children.setdefault(row.parent_id, []).append(row.id)

    totals: dict[int, int] = {}
    visiting: set[int] = set()

    def accumulate(category_id: int) -> int:
        if category_id in totals:
            return totals[category_id]
        # 历史坏数据可能形成环：遇到正在展开的节点就不再往里走
        if category_id in visiting:
            return direct.get(category_id, 0)
        visiting.add(category_id)
        total = direct.get(category_id, 0)
        for child_id in children.get(category_id, []):
            total += accumulate(child_id)
        visiting.discard(category_id)
        totals[category_id] = total
        return total

    for row in all_rows:
        if row.parent_id is None:
            accumulate(row.id)
    return totals


def get_category(db: Session, tenant_id: int, category_id: int) -> KnowledgeCategory:
    category = db.get(KnowledgeCategory, category_id)
    if category is None or category.tenant_id != tenant_id:
        raise CategoryError("分类不存在", status=404)
    return category


def resolve_category(
    db: Session, tenant_id: int, category_id: Optional[int]
) -> Optional[KnowledgeCategory]:
    if category_id is None:
        return None
    return get_category(db, tenant_id, category_id)


def descendant_ids(db: Session, tenant_id: int, category_id: int) -> list[int]:
    all_rows = list_categories(db, tenant_id)
    children: dict[Optional[int], list[int]] = {}
    for row in all_rows:
        children.setdefault(row.parent_id, []).append(row.id)
    result: list[int] = []
    stack = [category_id]
    while stack:
        current = stack.pop()
        result.append(current)
        stack.extend(children.get(current, []))
    return result


def _ensure_unique(
    db: Session,
    tenant_id: int,
    name: str,
    *,
    exclude_id: Optional[int] = None,
) -> None:
    """分类名称在租户内全局唯一（不区分大小写）。

    目录是给人按名字找东西的，同名分在两个分支下，折叠起来后完全分不清
    点的是哪一个；所以这里不按「同级」放行，整棵树里重名一律拒绝。
    """
    stmt = select(KnowledgeCategory.id).where(
        KnowledgeCategory.tenant_id == tenant_id,
        func.lower(KnowledgeCategory.name) == name.lower(),
    )
    if exclude_id is not None:
        stmt = stmt.where(KnowledgeCategory.id != exclude_id)
    if db.scalar(stmt.limit(1)) is not None:
        raise CategoryError("分类名称已存在", status=409)


def create_category(
    db: Session, tenant_id: int, *, name: str, parent_id: Optional[int]
) -> KnowledgeCategory:
    if parent_id is not None:
        get_category(db, tenant_id, parent_id)
    _ensure_unique(db, tenant_id, name.strip())
    category = KnowledgeCategory(
        tenant_id=tenant_id,
        parent_id=parent_id,
        name=name.strip(),
    )
    db.add(category)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise CategoryError("分类名称已存在", status=409) from exc
    db.refresh(category)
    return category


def update_category(
    db: Session,
    tenant_id: int,
    category_id: int,
    *,
    name: Optional[str],
    parent_id: Optional[int],
    parent_id_set: bool,
    sort_order: Optional[int],
) -> KnowledgeCategory:
    category = get_category(db, tenant_id, category_id)
    if name is not None:
        category.name = name.strip()
    if parent_id_set:
        if parent_id == category.id:
            raise CategoryError("分类不能移动到自身")
        if parent_id is not None:
            get_category(db, tenant_id, parent_id)
            for descendant in descendant_ids(db, tenant_id, category.id):
                if descendant == parent_id:
                    raise CategoryError("不能移动到自己的子分类")
        category.parent_id = parent_id
    if sort_order is not None:
        category.sort_order = sort_order
    _ensure_unique(
        db,
        tenant_id,
        category.name,
        exclude_id=category.id,
    )
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise CategoryError("分类名称已存在", status=409) from exc
    db.refresh(category)
    if name is not None:
        # 知识库上的 category 是展示冗余；改名后同步，避免卡片显示旧名字
        db.execute(
            update(KnowledgeBase)
            .where(KnowledgeBase.category_id == category.id)
            .values(category=category.name)
        )
        db.commit()
    return category


def delete_category(db: Session, tenant_id: int, category_id: int) -> None:
    category = get_category(db, tenant_id, category_id)
    has_child = db.scalar(
        select(func.count()).select_from(KnowledgeCategory).where(
            KnowledgeCategory.parent_id == category.id
        )
    )
    has_kb = db.scalar(
        select(func.count()).select_from(KnowledgeBase).where(
            KnowledgeBase.category_id == category.id,
            KnowledgeBase.is_deleted.is_(False),
        )
    )
    if int(has_child or 0) or int(has_kb or 0):
        raise CategoryError("分类非空，请先移动子分类或知识库", status=409)
    db.delete(category)
    db.commit()


def set_kb_category(
    db: Session, kb: KnowledgeBase, category: Optional[KnowledgeCategory]
) -> None:
    kb.category_id = category.id if category is not None else None
    kb.category = category.name if category is not None else None
