"""Modelos de Tesouraria (doc. mestre §6, Fase 5).

Contas de tesouraria (bancos e caixas) com saldo, movimentos (entradas/saídas) que afectam o saldo quando
confirmados, transferências internas entre contas, sessões de caixa (§6.4) e reconciliação com o extracto
bancário importado. Previsões de tesouraria ficam para mais tarde.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, false, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin, VersionMixin

ZERO = Decimal(0)


class TreasuryAccount(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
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
    # Só para caixas: se activo, a caixa só aceita movimentos com uma sessão aberta.
    requires_session: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)


class TreasuryMovement(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Movimento de uma conta. `direction` +1 entrada / −1 saída. Só os confirmados afectam o saldo."""

    __tablename__ = "treasury_movements"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    account_id: Mapped[str] = mapped_column(String(36), ForeignKey("treasury_accounts.id"), nullable=False, index=True)
    direction: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[str] = mapped_column(String(20), default="manual", nullable=False)  # receipt|payment|deposit|withdrawal|transfer|manual|fee|interest|cash_difference
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)  # draft|confirmed|reconciled|reversed
    movement_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    description: Mapped[str | None] = mapped_column(String(300))
    counterparty: Mapped[str | None] = mapped_column(String(200))
    reference: Mapped[str | None] = mapped_column(String(60))
    source_type: Mapped[str] = mapped_column(String(20), default="manual", nullable=False)  # manual|settlement|transfer|cash_session|bank_statement|reversal
    source_id: Mapped[str | None] = mapped_column(String(36), index=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[str | None] = mapped_column(String(36))
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cash_session_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("treasury_cash_sessions.id", name="fk_treasury_movements_cash_session"), index=True)
    match_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("treasury_reconciliation_matches.id", name="fk_treasury_movements_match"), index=True)
    # Estorno: o movimento inverso aponta para o original e vice-versa. Os dois contam no saldo.
    reverses_id: Mapped[str | None] = mapped_column(String(36), index=True)
    reversed_by_id: Mapped[str | None] = mapped_column(String(36))


class TreasuryTransfer(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Transferência interna entre contas (inclui depósitos e levantamentos). Pode ter encargos."""

    __tablename__ = "treasury_transfers"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    source_account_id: Mapped[str] = mapped_column(String(36), ForeignKey("treasury_accounts.id"), nullable=False)
    dest_account_id: Mapped[str] = mapped_column(String(36), ForeignKey("treasury_accounts.id"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    fee: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    transfer_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)  # draft|executed|cancelled|reversed
    reference: Mapped[str | None] = mapped_column(String(60))
    notes: Mapped[str | None] = mapped_column(String(300))
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversal_reason: Mapped[str | None] = mapped_column(String(300))


class CashSession(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Sessão de caixa (§6.4): aberta → em conferência → fechada. Uma só sessão activa por caixa."""

    __tablename__ = "treasury_cash_sessions"
    __table_args__ = (
        Index("uq_treasury_cash_sessions_active", "account_id", unique=True,
              sqlite_where=text("status <> 'closed'"), postgresql_where=text("status <> 'closed'")),
    )

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    account_id: Mapped[str] = mapped_column(String(36), ForeignKey("treasury_accounts.id"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="open", nullable=False)  # open|counting|closed
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    opened_by: Mapped[str] = mapped_column(String(36), nullable=False)
    opening_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    expected_amount: Mapped[Decimal | None] = mapped_column(DecimalType(18, 2))
    counted_amount: Mapped[Decimal | None] = mapped_column(DecimalType(18, 2))
    denominations: Mapped[list | None] = mapped_column(JSON)  # [{"value": "1000", "quantity": 5}]
    counted_by: Mapped[str | None] = mapped_column(String(36))
    difference: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    difference_reason: Mapped[str | None] = mapped_column(String(300))
    difference_movement_id: Mapped[str | None] = mapped_column(String(36))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[str | None] = mapped_column(String(36))
    notes: Mapped[str | None] = mapped_column(String(300))


class BankStatement(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Extracto bancário importado e a sua reconciliação."""

    __tablename__ = "treasury_bank_statements"

    account_id: Mapped[str] = mapped_column(String(36), ForeignKey("treasury_accounts.id"), nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(200), nullable=False)
    file_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    file_format: Mapped[str] = mapped_column(String(10), nullable=False)  # csv|ofx|xlsx
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    opening_balance: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    closing_balance: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    # in_progress|with_differences|validated|closed|cancelled
    status: Mapped[str] = mapped_column(String(20), default="in_progress", nullable=False)
    difference: Mapped[Decimal | None] = mapped_column(DecimalType(18, 2))
    difference_reason: Mapped[str | None] = mapped_column(String(300))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[str | None] = mapped_column(String(36))

    lines: Mapped[list["BankStatementLine"]] = relationship(
        cascade="all, delete-orphan", order_by="BankStatementLine.line_no", lazy="selectin")


class BankStatementLine(IdMixin, VersionMixin, Base):
    """Linha do extracto. `amount` com sinal: positivo entra na conta, negativo sai."""

    __tablename__ = "treasury_bank_statement_lines"

    statement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("treasury_bank_statements.id", name="fk_treasury_statement_lines_statement"),
        nullable=False, index=True)
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    line_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    description: Mapped[str | None] = mapped_column(String(300))
    reference: Mapped[str | None] = mapped_column(String(100))
    external_id: Mapped[str | None] = mapped_column(String(100))
    match_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("treasury_reconciliation_matches.id", name="fk_treasury_statement_lines_match"), index=True)


class ReconciliationMatch(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Correspondência entre linhas do extracto e movimentos com a mesma soma (um-a-um ou agrupada)."""

    __tablename__ = "treasury_reconciliation_matches"

    statement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("treasury_bank_statements.id", name="fk_treasury_matches_statement"),
        nullable=False, index=True)
    method: Mapped[str] = mapped_column(String(20), nullable=False)  # reference|date_amount|manual|bank_origin|netted


class ForecastItem(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Entrada ou saída prevista à mão (salários, rendas, impostos...), única ou mensal. Só serve a previsão de caixa."""

    __tablename__ = "treasury_forecast_items"

    description: Mapped[str] = mapped_column(String(200), nullable=False)
    direction: Mapped[int] = mapped_column(Integer, nullable=False)  # +1 entrada / −1 saída
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    first_date: Mapped[date] = mapped_column(Date, nullable=False)
    recurrence: Mapped[str] = mapped_column(String(10), default="once", nullable=False)  # once | monthly
    end_date: Mapped[date | None] = mapped_column(Date)
