"""Modelos de Contabilidade (doc. mestre §9, Fase 6 — módulo de evolução).

Baseline técnica: plano de contas, diários, períodos, lançamentos (partida dobrada) e um mapeamento
de contas para gerar lançamentos automáticos a partir dos eventos de facturação. O plano de contas por
defeito e as regras de lançamento TÊM DE SER VALIDADOS por um contabilista habilitado em Angola (§9).
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin, VersionMixin

ZERO = Decimal(0)


class Account(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Conta do plano de contas. Só as contas de movimento (`is_postable`) recebem lançamentos."""

    __tablename__ = "accounts_chart"
    __table_args__ = (UniqueConstraint("company_id", "code", name="uq_accounts_chart_company_code"),)

    code: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    nature: Mapped[str] = mapped_column(String(12), nullable=False)  # asset|liability|equity|income|expense
    is_postable: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    parent_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("accounts_chart.id"))
    currency: Mapped[str | None] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


class Journal(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "accounting_journals"
    __table_args__ = (UniqueConstraint("company_id", "code", name="uq_accounting_journals_company_code"),)

    code: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    journal_type: Mapped[str] = mapped_column(String(20), default="general", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


class FiscalYear(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Exercício económico (§9). Entidade concreta que agrupa os períodos (meses) e é **autoritativa**:
    nenhum lançamento entra num exercício fechado. O fecho do exercício fecha os seus períodos."""

    __tablename__ = "fiscal_years"
    __table_args__ = (UniqueConstraint("company_id", "code", name="uq_fiscal_years_company_code"),)

    code: Mapped[str] = mapped_column(String(10), nullable=False)       # ex.: "2026" (ano civil de início)
    name: Mapped[str | None] = mapped_column(String(100))               # ex.: "Exercício 2026"
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(10), default="open", nullable=False)  # open|closed
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[str | None] = mapped_column(String(36))


class AccountingPeriod(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "accounting_periods"
    __table_args__ = (UniqueConstraint("company_id", "code", name="uq_accounting_periods_company_code"),)

    code: Mapped[str] = mapped_column(String(20), nullable=False)       # ex.: 2026 ou 2026-01
    fiscal_year_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("fiscal_years.id"), index=True)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(10), default="open", nullable=False)  # open|closed
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[str | None] = mapped_column(String(36))


class JournalEntry(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Lançamento contabilístico. Débitos = créditos. Só os lançamentos `posted` entram no razão/balancete."""

    __tablename__ = "journal_entries"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    journal_id: Mapped[str] = mapped_column(String(36), ForeignKey("accounting_journals.id"), nullable=False, index=True)
    entry_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(String(300))
    reference: Mapped[str | None] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)  # draft|posted|cancelled
    source_type: Mapped[str] = mapped_column(String(60), default="manual", nullable=False)  # ou o tipo do evento
    source_id: Mapped[str | None] = mapped_column(String(36), index=True)
    total_debit: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    total_credit: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    posted_by: Mapped[str | None] = mapped_column(String(36))

    lines: Mapped[list["JournalEntryLine"]] = relationship(
        back_populates="entry", cascade="all, delete-orphan", lazy="selectin"
    )


class JournalEntryLine(IdMixin, Base):
    __tablename__ = "journal_entry_lines"

    entry_id: Mapped[str] = mapped_column(String(36), ForeignKey("journal_entries.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[str] = mapped_column(String(36), ForeignKey("accounts_chart.id"), nullable=False, index=True)
    account_code: Mapped[str | None] = mapped_column(String(20))
    debit: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    credit: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    description: Mapped[str | None] = mapped_column(String(300))
    cost_center: Mapped[str | None] = mapped_column(String(60))

    entry: Mapped[JournalEntry] = relationship(back_populates="lines")


class AccountMapping(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Contas usadas nos lançamentos automáticos (uma linha por empresa). A configurar pelo contabilista."""

    __tablename__ = "accounting_mappings"
    __table_args__ = (UniqueConstraint("company_id", name="uq_accounting_mappings_company"),)

    customers_account_id: Mapped[str | None] = mapped_column(String(36))
    suppliers_account_id: Mapped[str | None] = mapped_column(String(36))
    sales_account_id: Mapped[str | None] = mapped_column(String(36))
    purchases_account_id: Mapped[str | None] = mapped_column(String(36))
    vat_payable_account_id: Mapped[str | None] = mapped_column(String(36))
    vat_recoverable_account_id: Mapped[str | None] = mapped_column(String(36))
    # Conta da retenção na fonte retida pelo cliente (activo: imposto a recuperar do Estado).
    retention_receivable_account_id: Mapped[str | None] = mapped_column(String(36))
    cash_account_id: Mapped[str | None] = mapped_column(String(36))
    bank_account_id: Mapped[str | None] = mapped_column(String(36))
    sales_journal_id: Mapped[str | None] = mapped_column(String(36))
    purchases_journal_id: Mapped[str | None] = mapped_column(String(36))
    treasury_journal_id: Mapped[str | None] = mapped_column(String(36))


class AccountingEventLog(IdMixin, Base):
    """Marca os eventos já lançados pela contabilidade (consumidor independente do outbox)."""

    __tablename__ = "accounting_event_log"
    __table_args__ = (UniqueConstraint("company_id", "event_id", name="uq_accounting_event_log_event"),)

    company_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    event_id: Mapped[str] = mapped_column(String(36), nullable=False)
    entry_id: Mapped[str | None] = mapped_column(String(36))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
