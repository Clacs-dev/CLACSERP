from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from app.schemas.common import ORMModel

Code = Annotated[str, Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9_.\-]+$")]
Amount = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)]
Nature = Literal["asset", "liability", "equity", "income", "expense"]


# ---------- Plano de contas ----------
class AccountIn(BaseModel):
    code: Code
    name: str = Field(min_length=1, max_length=150)
    nature: Nature
    is_postable: bool = True
    parent_id: str | None = None
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    status: Literal["active", "inactive"] = "active"


class AccountOut(ORMModel):
    id: str
    code: str
    name: str
    nature: str
    is_postable: bool
    parent_id: str | None
    currency: str | None
    status: str


# ---------- Diários ----------
class JournalIn(BaseModel):
    code: Code
    name: str = Field(min_length=1, max_length=100)
    journal_type: str = Field(default="general", max_length=20)
    status: Literal["active", "inactive"] = "active"


class JournalOut(ORMModel):
    id: str
    code: str
    name: str
    journal_type: str
    status: str


# ---------- Exercícios ----------
class FiscalYearIn(BaseModel):
    year: int = Field(ge=1900, le=2200, description="Ano civil de início do exercício")
    name: str | None = Field(default=None, max_length=100)
    generate_periods: bool = Field(default=True, description="Gerar automaticamente os 12 períodos mensais")


class FiscalYearOut(ORMModel):
    id: str
    code: str
    name: str | None
    start_date: date
    end_date: date
    status: str
    closed_at: datetime | None


# ---------- Períodos ----------
class PeriodIn(BaseModel):
    code: Code
    start_date: date
    end_date: date
    status: Literal["open", "closed"] = "open"
    fiscal_year_id: str | None = None


class PeriodOut(ORMModel):
    id: str
    code: str
    fiscal_year_id: str | None
    start_date: date
    end_date: date
    status: str


# ---------- Lançamentos ----------
class EntryLineIn(BaseModel):
    account_id: str
    debit: Amount = Decimal(0)
    credit: Amount = Decimal(0)
    description: str | None = Field(default=None, max_length=300)
    cost_center: str | None = Field(default=None, max_length=60)


class EntryIn(BaseModel):
    journal_id: str
    entry_date: date | None = None
    description: str | None = Field(default=None, max_length=300)
    reference: str | None = Field(default=None, max_length=60)
    lines: list[EntryLineIn] = Field(min_length=2)


class EntryLineOut(ORMModel):
    id: str
    account_id: str
    account_code: str | None
    debit: Decimal
    credit: Decimal
    description: str | None
    cost_center: str | None


class EntryOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    journal_id: str
    entry_date: date
    description: str | None
    reference: str | None
    status: str
    source_type: str
    source_id: str | None
    total_debit: Decimal
    total_credit: Decimal
    posted_at: datetime | None
    lines: list[EntryLineOut]


# ---------- Mapeamento ----------
class MappingIn(BaseModel):
    customers_account_id: str | None = None
    suppliers_account_id: str | None = None
    sales_account_id: str | None = None
    purchases_account_id: str | None = None
    vat_payable_account_id: str | None = None
    vat_recoverable_account_id: str | None = None
    retention_receivable_account_id: str | None = None
    cash_account_id: str | None = None
    bank_account_id: str | None = None
    sales_journal_id: str | None = None
    purchases_journal_id: str | None = None
    treasury_journal_id: str | None = None


class MappingOut(MappingIn):
    id: str


class TrialBalanceRow(BaseModel):
    account_id: str
    account_code: str | None
    account_name: str | None
    debit: Decimal
    credit: Decimal
    balance: Decimal


class LedgerLineOut(BaseModel):
    entry_id: str
    date: date
    doc_number: str | None
    reference: str | None
    account_code: str
    description: str | None
    source_type: str
    source_id: str | None
    cost_center: str | None
    debit: Decimal
    credit: Decimal
    balance: Decimal


class LedgerOut(BaseModel):
    """Saldos em débito − crédito: positivo é saldo devedor, negativo é saldo credor."""

    account_id: str
    account_code: str
    account_name: str
    nature: str
    date_from: date
    date_to: date
    opening_balance: Decimal
    total_debit: Decimal
    total_credit: Decimal
    closing_balance: Decimal
    lines: list[LedgerLineOut]


class ReasonIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


# ---------- Demonstrações financeiras ----------
class StatementLine(BaseModel):
    account_code: str
    account_name: str | None
    amount: Decimal


class IncomeStatementOut(BaseModel):
    revenues: list[StatementLine]
    expenses: list[StatementLine]
    total_revenues: Decimal
    total_expenses: Decimal
    net_result: Decimal


class BalanceSheetOut(BaseModel):
    assets: list[StatementLine]
    liabilities: list[StatementLine]
    equity: list[StatementLine]
    total_assets: Decimal
    total_liabilities: Decimal
    total_equity: Decimal
    result_for_period: Decimal
    total_liabilities_equity: Decimal
    balanced: bool


class FinancialStatementsOut(BaseModel):
    date_from: date | None
    date_to: date
    income_statement: IncomeStatementOut
    balance_sheet: BalanceSheetOut
