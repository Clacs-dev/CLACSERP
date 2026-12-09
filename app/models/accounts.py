"""Modelos de Contas Correntes (doc. mestre §5, Fase 4).

Os **documentos em aberto** (open items) nascem dos eventos de facturação (Vendas e Compras).
As **liquidações** (recebimentos de clientes e pagamentos a fornecedores) alocam-se a esses documentos;
o que sobra fica como **adiantamento** (por aplicar). Compensação NC↔FT e cobranças ficam para a Fase 4b.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin

ZERO = Decimal(0)


class OpenItem(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Documento em aberto de um parceiro. `kind`: receivable (cliente) ou payable (fornecedor).
    `original_amount` com sinal (factura +, nota de crédito −). Saldo = original − liquidado."""

    __tablename__ = "open_items"
    __table_args__ = (UniqueConstraint("company_id", "source_doc_id", name="uq_open_items_source"),)

    kind: Mapped[str] = mapped_column(String(12), nullable=False, index=True)  # receivable | payable
    party_type: Mapped[str] = mapped_column(String(12), nullable=False)        # customer | supplier
    party_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    party_name: Mapped[str | None] = mapped_column(String(200))
    source_doc_type: Mapped[str] = mapped_column(String(10), nullable=False)
    source_doc_id: Mapped[str] = mapped_column(String(36), nullable=False)
    source_doc_number: Mapped[str | None] = mapped_column(String(40))
    issue_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date | None] = mapped_column(Date, index=True)
    currency: Mapped[str] = mapped_column(String(3), default="AOA", nullable=False)
    original_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    settled_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="open", nullable=False)  # open | partially_settled | settled


class Settlement(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Recebimento (de cliente) ou pagamento (a fornecedor). O remanescente não alocado é adiantamento."""

    __tablename__ = "settlements"

    number: Mapped[int | None] = mapped_column()
    doc_number: Mapped[str | None] = mapped_column(String(40))
    kind: Mapped[str] = mapped_column(String(12), nullable=False, index=True)  # receipt | payment
    party_type: Mapped[str] = mapped_column(String(12), nullable=False)
    party_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    party_name: Mapped[str | None] = mapped_column(String(200))
    settlement_date: Mapped[date] = mapped_column(Date, nullable=False)
    method: Mapped[str] = mapped_column(String(20), default="transfer", nullable=False)
    reference: Mapped[str | None] = mapped_column(String(60))
    currency: Mapped[str] = mapped_column(String(3), default="AOA", nullable=False)
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    allocated_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="confirmed", nullable=False)  # confirmed | pending_approval | reversed
    notes: Mapped[str | None] = mapped_column(String(300))
    treasury_account_id: Mapped[str | None] = mapped_column(String(36))  # conta onde o dinheiro entra/sai
    submitted_by: Mapped[str | None] = mapped_column(String(36))
    approved_by: Mapped[str | None] = mapped_column(String(36))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    allocations: Mapped[list["SettlementAllocation"]] = relationship(
        back_populates="settlement", cascade="all, delete-orphan", lazy="selectin"
    )


class SettlementAllocation(IdMixin, Base):
    __tablename__ = "settlement_allocations"

    settlement_id: Mapped[str] = mapped_column(String(36), ForeignKey("settlements.id", ondelete="CASCADE"), index=True)
    open_item_id: Mapped[str] = mapped_column(String(36), ForeignKey("open_items.id"), nullable=False, index=True)
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    allocated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    settlement: Mapped[Settlement] = relationship(back_populates="allocations")
