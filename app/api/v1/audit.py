from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.models import AuditLog
from app.schemas.admin import AuditLogOut
from app.schemas.common import Page

router = APIRouter(prefix="/audit-logs", tags=["Auditoria"])


@router.get("", response_model=Page[AuditLogOut], summary="Trilho de auditoria da empresa activa")
def list_audit_logs(
    entity: str | None = None,
    entity_id: str | None = None,
    action: str | None = None,
    user_id: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(require_permission("admin.audit.read")),
    db: Session = Depends(get_db),
):
    query = select(AuditLog).where(AuditLog.company_id == ctx.company.id)
    filters = {
        AuditLog.entity: entity,
        AuditLog.entity_id: entity_id,
        AuditLog.action: action,
        AuditLog.user_id: user_id,
    }
    for column, value in filters.items():
        if value:
            query = query.where(column == value)
    if date_from:
        query = query.where(AuditLog.created_at >= date_from)
    if date_to:
        query = query.where(AuditLog.created_at <= date_to)

    total = db.scalar(select(func.count()).select_from(query.subquery()))
    items = db.scalars(query.order_by(AuditLog.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=items, total=total, page=page, size=size)
