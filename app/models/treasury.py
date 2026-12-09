"""Modelos de Tesouraria (doc. mestre §6, Fase 5).

MVP: contas de tesouraria (bancos e caixas) com saldo, movimentos (entradas/saídas) que afectam o saldo
quando confirmados, transferências internas entre contas e reconciliação simples (marcar movimento como
reconciliado). Sessões de caixa, importação de extractos/auto-matching e previsões ficam para a Fase 5b.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin

ZERO = Decimal(0)


class TreasuryAccount(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Conta de tesouraria: banco ou caixa. `current_balance` = saldo inicial + movimentos confirmados."""

    __tablename__ = "treasury_accounts"
    __table_args__ = (UniqueConstraint("company_id", "code", name="uq_treasury_accounts_company_code"),)

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    account_type: Mapped[str] = mapped_column(String(10), nullable=False)  # bank | cash
    bank_name: Mapped[str | None] = mapped_column(String(100))
    account_number: Mapped[str | None] = mapped_column(String(50))
    iban: Mapped[str | None] = mapped_column(String(50))
    currency: Mapped[str] = mapped_column(String(3), default="AOA", nullable=False)
    opening_balance: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    opening_date: Mapped[date | None] = mapped_column(Date)
    current_balance: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


class TreasuryMovement(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Movimento de uma conta. `direction` +1 entrada / −1 saída. Só os confirmados afectam o saldo."""

    __tablename__ = "treasury_movements"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    account_id: Mapped[str] = mapped_column(String(36), ForeignKey("treasury_accounts.id"), nullable=False, index=True)
    direction: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[str] = mapped_column(String(20), default="manual", nullable=False)  # receipt|payment|deposit|withdrawal|transfer|manual|fee
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)  # draft|confirmed|reconciled|reversed
    movement_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    description: Mapped[str | None] = mapped_column(String(300))
    counterparty: Mapped[str | None] = mapped_column(String(200))
    reference: Mapped[str | None] = mapped_column(String(60))
    source_type: Mapped[str] = mapped_column(String(20), default="manual", nullable=False)  # manual|settlement|transfer
    source_id: Mapped[str | None] = mapped_column(String(36), index=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[str | None] = mapped_column(String(36))
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TreasuryTransfer(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Transferência interna entre contas (inclui depósitos e levantamentos). Pode ter encargos."""

    __tablename__ = "treasury_transfers"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    source_account_id: Mapped[str] = mapped_column(String(36), ForeignKey("treasury_accounts.id"), nullable=False)
    dest_account_id: Mapped[str] = mapped_column(String(36), ForeignKey("treasury_accounts.id"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    fee: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    transfer_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)  # draft|executed|cancelled
    reference: Mapped[str | None] = mapped_column(String(60))
    notes: Mapped[str | None] = mapped_column(String(300))
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
