from sqlalchemy.orm import Session

from app.core.context import get_correlation_id
from app.models import Company, DomainEvent


def emit(db: Session, company: Company, event_type: str, aggregate: str, aggregate_id: str, payload: dict) -> DomainEvent:
    """Grava o evento na transacção corrente (padrão outbox): ou fica tudo gravado, ou nada."""
    event = DomainEvent(
        tenant_id=company.tenant_id,
        company_id=company.id,
        event_type=event_type,
        aggregate=aggregate,
        aggregate_id=aggregate_id,
        payload=payload,
        correlation_id=get_correlation_id(),
    )
    db.add(event)
    return event
