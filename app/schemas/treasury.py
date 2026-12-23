from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from app.schemas.common import ORMModel

Code = Annotated[str, Field(min_length=1, max_length=30, pattern=r"^[A-Za-z0-9_.\-]+$")]
Amount = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]
Signed = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)]


# ---------- Contas ----------
class AccountIn(BaseModel):
    code: Code
    name: str = Field(min_length=1, max_length=100)
    account_type: Literal["bank", "cash"]
    bank_name: str | None = Field(default=None, max_length=100)
    account_number: str | None = Field(default=None, max_length=50)
    iban: str | None = Field(default=None, max_length=50)
    currency: str = Field(default="AOA", min_length=3, max_length=3)
    opening_balance: Signed = Decimal(0)
    opening_date: date | None = None
    status: Literal["active", "inactive"] = "active"
    requires_session: bool = False  # caixas: só aceita movimentos com sessão aberta


class AccountOut(ORMModel):
    id: str
    code: str
    name: str
    account_type: str
    bank_name: str | None
    account_number: str | None
    iban: str | None
    currency: str
    opening_balance: Decimal
    current_balance: Decimal
    status: str
    requires_session: bool


# ---------- Movimentos ----------
class MovementIn(BaseModel):
    account_id: str
    direction: Literal["in", "out"]
    amount: Amount
    category: Literal["manual", "receipt", "payment", "deposit", "withdrawal", "fee", "interest"] = "manual"
    movement_date: date | None = None
    description: str | None = Field(default=None, max_length=300)
    counterparty: str | None = Field(default=None, max_length=200)
    reference: str | None = Field(default=None, max_length=60)


class MovementOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    account_id: str
    direction: int
    category: str
    status: str
    movement_date: date
    amount: Decimal
    description: str | None
    counterparty: str | None
    reference: str | None
    source_type: str
    source_id: str | None
    reconciled_at: datetime | None
    cash_session_id: str | None
    match_id: str | None
    reverses_id: str | None
    reversed_by_id: str | None


# ---------- Transferências ----------
class TransferIn(BaseModel):
    source_account_id: str
    dest_account_id: str
    amount: Amount
    fee: Signed = Decimal(0)
    transfer_date: date | None = None
    reference: str | None = Field(default=None, max_length=60)
    notes: str | None = Field(default=None, max_length=300)


class TransferOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    source_account_id: str
    dest_account_id: str
    amount: Decimal
    fee: Decimal
    transfer_date: date
    status: str
    reference: str | None
    notes: str | None
    reversed_at: datetime | None
    reversal_reason: str | None


class PositionOut(BaseModel):
    currency: str
    accounts: int
    balance: Decimal


class RejectionIn(BaseModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=250)]


class ReversalIn(RejectionIn):
    reversal_date: date | None = None


class TransferReversalIn(ReversalIn):
    refund_fee: bool = True  # falso: o banco não devolveu os encargos


class ReasonIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


# ---------- Sessões de caixa ----------
class CashSessionIn(BaseModel):
    account_id: str
    opening_amount: Signed  # fundo contado na abertura
    notes: str | None = Field(default=None, max_length=300)


class CashMoveIn(BaseModel):
    other_account_id: str  # de onde vem o reforço ou para onde vai a sangria
    amount: Amount
    reference: str | None = Field(default=None, max_length=60)
    notes: str | None = Field(default=None, max_length=300)


class DenominationIn(BaseModel):
    value: Amount
    quantity: int = Field(ge=0, le=1_000_000)


class CashCountIn(BaseModel):
    counted_amount: Signed | None = None
    denominations: list[DenominationIn] = Field(default=[], max_length=50)


class CashSessionOut(ORMModel):
    id: str
    doc_number: str | None
    account_id: str
    status: str
    opened_at: datetime
    opened_by: str
    opening_amount: Decimal
    total_in: Decimal
    total_out: Decimal
    expected_amount: Decimal
    counted_amount: Decimal | None
    counted_by: str | None
    denominations: list[dict] | None
    difference: Decimal
    difference_reason: str | None
    difference_movement_id: str | None
    closed_at: datetime | None
    closed_by: str | None
    notes: str | None


# ---------- Reconciliação bancária ----------
class StatementLineOut(ORMModel):
    id: str
    line_no: int
    line_date: date
    amount: Decimal
    description: str | None
    reference: str | None
    match_id: str | None


class StatementSummary(ORMModel):
    id: str
    account_id: str
    file_name: str
    file_format: str
    period_start: date
    period_end: date
    opening_balance: Decimal
    closing_balance: Decimal
    status: str
    difference: Decimal | None
    difference_reason: str | None
    closed_at: datetime | None
    closed_by: str | None


class StatementOut(StatementSummary):
    pending_lines: int
    reconciled_balance: Decimal
    lines: list[StatementLineOut]
    outstanding_movements: list[MovementOut]  # confirmados no ERP que o banco ainda não mostra


class MatchIn(BaseModel):
    line_ids: list[str] = Field(default=[], max_length=200)  # vazio: os movimentos anulam-se entre si
    movement_ids: list[str] = Field(min_length=1, max_length=200)


class BankMovementIn(BaseModel):
    category: Literal["fee", "interest", "manual"]
    description: str | None = Field(default=None, max_length=300)


# ---------- Previsão de caixa ----------
class ForecastItemIn(BaseModel):
    description: str = Field(min_length=2, max_length=200)
    direction: Literal[1, -1] = Field(description="1 entrada, -1 saída")
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    currency: str | None = Field(default=None, min_length=3, max_length=3, description="Omitido: moeda base")
    first_date: date
    recurrence: Literal["once", "monthly"] = "once"
    end_date: date | None = Field(default=None, description="Só nas mensais; omitido: sem fim")


class ForecastItemOut(ORMModel):
    id: str
    description: str
    direction: int
    amount: Decimal
    currency: str
    first_date: date
    recurrence: str
    end_date: date | None


class ForecastPeriodOut(BaseModel):
    start: date
    end: date
    inflow: Decimal
    outflow: Decimal
    balance: Decimal
    by_source: dict[str, Decimal]  # receivables, promises, payables, pending_payments, draft_movements, planned, orders


class ForecastCurrencyOut(BaseModel):
    currency: str
    opening_balance: Decimal
    closing_balance: Decimal
    overdue_receivables: Decimal = Field(description="Dívida vencida de clientes sem promessa: fora do saldo previsto")
    first_negative_date: date | None
    periods: list[ForecastPeriodOut]


class ForecastOut(BaseModel):
    date_from: date
    date_to: date
    period: str
    includes_orders: bool
    currencies: list[ForecastCurrencyOut]
