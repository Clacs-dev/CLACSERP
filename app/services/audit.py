from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.core.context import get_correlation_id
from app.models import AuditLog


def _jsonable(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Valores anteriores/novos apenas dos campos que mudaram."""
    return {
        k: {"old": _jsonable(before.get(k)), "new": _jsonable(v)}
        for k, v in after.items()
        if before.get(k) != v
    }


def record(
    db: Session,
    *,
    action: str,
    entity: str,
    entity_id: str | None = None,
    tenant_id: str | None = None,
    company_id: str | None = None,
    user_id: str | None = None,
    changes: dict | None = None,
    reason: str | None = None,
    ip_address: str | None = None,
) -> AuditLog:
    """Acrescenta o registo à transacção do chamador: fica gravado só se a operação for gravada."""
    log = AuditLog(
        tenant_id=tenant_id,
        company_id=company_id,
        user_id=user_id,
        action=action,
        entity=entity,
        entity_id=entity_id,
        changes={k: _jsonable(v) for k, v in changes.items()} if changes else None,
        reason=reason,
        ip_address=ip_address,
        correlation_id=get_correlation_id(),
    )
    db.add(log)
    return log
