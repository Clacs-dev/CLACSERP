"""Modelos de Contas Correntes (doc. mestre §5, Fase 4).

Os **documentos em aberto** (open items) nascem dos eventos de facturação (Vendas e Compras).
As **liquidações** (recebimentos de clientes e pagamentos a fornecedores) alocam-se a esses documentos;
o que sobra fica como **adiantamento** (por aplicar). Uma liquidação errada estorna-se: nunca se apaga.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin, VersionMixin

ZERO = Decimal(0)


class OpenItem(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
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
    exchange_rate: Mapped[Decimal | None] = mapped_column(DecimalType(18, 6))  # câmbio do documento de origem
    original_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    settled_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="open", nullable=False)  # open | partially_settled | settled


class Settlement(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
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
    exchange_rate: Mapped[Decimal | None] = mapped_column(DecimalType(18, 6))  # 1 unidade da moeda em moeda base
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    allocated_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="confirmed", nullable=False)  # confirmed | pending_approval | rejected | reversed
    notes: Mapped[str | None] = mapped_column(String(300))
    treasury_account_id: Mapped[str | None] = mapped_column(String(36))  # conta onde o dinheiro entra/sai
    submitted_by: Mapped[str | None] = mapped_column(String(36))
    approved_by: Mapped[str | None] = mapped_column(String(36))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversed_by: Mapped[str | None] = mapped_column(String(36))
    reversal_date: Mapped[date | None] = mapped_column(Date)  # data com efeito no extracto e na contabilidade
    reversal_reason: Mapped[str | None] = mapped_column(String(300))
    rejection_reason: Mapped[str | None] = mapped_column(String(300))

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


class Compensation(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Compensação: notas de crédito (ou devoluções a fornecedor) aplicadas a facturas do mesmo parceiro.

    Não entra nem sai dinheiro e o saldo do parceiro não muda; só ficam liquidados os documentos entre si.
    """

    __tablename__ = "compensations"

    number: Mapped[int | None] = mapped_column()
    doc_number: Mapped[str | None] = mapped_column(String(40))
    kind: Mapped[str] = mapped_column(String(12), nullable=False, index=True)  # receivable | payable
    party_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    party_name: Mapped[str | None] = mapped_column(String(200))
    compensation_date: Mapped[date] = mapped_column(Date, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="confirmed", nullable=False)  # confirmed | reversed
    notes: Mapped[str | None] = mapped_column(String(300))
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversed_by: Mapped[str | None] = mapped_column(String(36))
    reversal_date: Mapped[date | None] = mapped_column(Date)
    reversal_reason: Mapped[str | None] = mapped_column(String(300))

    lines: Mapped[list["CompensationLine"]] = relationship(cascade="all, delete-orphan", lazy="selectin")


class CompensationLine(IdMixin, Base):
    """`amount` com o sinal do documento: positivo na factura, negativo na nota de crédito. Somam zero."""

    __tablename__ = "compensation_lines"

    compensation_id: Mapped[str] = mapped_column(String(36), ForeignKey("compensations.id", ondelete="CASCADE"), index=True)
    open_item_id: Mapped[str] = mapped_column(String(36), ForeignKey("open_items.id"), nullable=False, index=True)
    source_doc_number: Mapped[str | None] = mapped_column(String(40))
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)


class PaymentPromise(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Promessa de pagamento de um cliente sobre uma factura. Só se guarda se foi anulada: o resto do estado
    (pendente, cumprida, falhada) calcula-se do que já foi liquidado (ver services/promises.py)."""

    __tablename__ = "payment_promises"

    customer_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    customer_name: Mapped[str | None] = mapped_column(String(200))
    open_item_id: Mapped[str] = mapped_column(String(36), ForeignKey("open_items.id"), nullable=False, index=True)
    made_on: Mapped[date] = mapped_column(Date, nullable=False)
    promised_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    settled_before: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)  # já liquidado ao prometer
    contact: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(String(300))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(String(300))


class CollectionReminder(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Lembrete de cobrança a um cliente com dívida vencida (§5.6). draft → sent / cancelled.
    O envio efectivo (email/WhatsApp) fica para os conectores externos; aqui regista-se o aviso."""

    __tablename__ = "collection_reminders"

    customer_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    customer_name: Mapped[str | None] = mapped_column(String(200))
    as_of: Mapped[date] = mapped_column(Date, nullable=False)
    level: Mapped[int] = mapped_column(Integer, default=1, nullable=False)  # 1=1º aviso, 2=2º, 3=pré-contencioso
    amount_overdue: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    oldest_due_date: Mapped[date | None] = mapped_column(Date)
    max_days_overdue: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    open_items_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    channel: Mapped[str] = mapped_column(String(20), default="email", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    notes: Mapped[str | None] = mapped_column(String(300))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_by: Mapped[str | None] = mapped_column(String(36))
