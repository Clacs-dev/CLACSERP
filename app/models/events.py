from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, utcnow


class DomainEvent(IdMixin, Base):
    """Outbox de eventos de negócio (§11.4): gravado na mesma transacção do documento.

    Os módulos seguintes (Inventários, Contas Correntes, Contabilidade) consomem estes eventos
    de forma idempotente, usando o id do evento.
    """

    __tablename__ = "domain_events"
    __table_args__ = (Index("ix_domain_events_pending", "processed_at", "created_at"),)

    tenant_id: Mapped[str] = mapped_column(String(36), ForeignKey("tenants.id"), nullable=False)
    company_id: Mapped[str] = mapped_column(String(36), ForeignKey("companies.id"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(60), nullable=False)
    aggregate: Mapped[str] = mapped_column(String(50), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(36), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(1000))
