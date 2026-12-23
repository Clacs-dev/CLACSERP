from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from app.schemas.common import ORMModel

Amount = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]


class OpenItemOut(BaseModel):
    id: str
    kind: str
    party_type: str
    party_id: str
    party_name: str | None
    source_doc_type: str
    source_doc_number: str | None
    issue_date: date
    due_date: date | None
    currency: str
    original_amount: Decimal
    settled_amount: Decimal
    balance: Decimal
    status: str
    overdue: bool


class AllocationIn(BaseModel):
    open_item_id: str
    amount: Amount


class SettlementIn(BaseModel):
    party_id: str
    amount: Amount
    account_id: str | None = None   # conta de tesouraria onde o dinheiro entra/sai (opcional)
    settlement_date: date | None = None
    method: Literal["cash", "transfer", "tpa", "cheque", "other"] = "transfer"
    reference: str | None = Field(default=None, max_length=60)
    currency: str | None = Field(default=None, min_length=3, max_length=3, description="Omitido: moeda base")
    exchange_rate: Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=6)] | None = Field(
        default=None, description="Câmbio do dia; omitido: a taxa registada para a data")
    notes: str | None = Field(default=None, max_length=300)
    allocations: list[AllocationIn] = []  # vazio = fica tudo por aplicar (adiantamento)


class AllocateIn(BaseModel):
    allocations: list[AllocationIn] = Field(min_length=1)


class AllocationOut(ORMModel):
    id: str
    open_item_id: str
    amount: Decimal


class SettlementOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    kind: str
    party_type: str
    party_id: str
    party_name: str | None
    settlement_date: date
    method: str
    reference: str | None
    currency: str
    exchange_rate: Decimal | None
    amount: Decimal
    allocated_amount: Decimal
    unapplied: Decimal
    status: str
    allocations: list[AllocationOut]  # num estorno ficam como histórico
    reversal_date: date | None
    reversal_reason: str | None
    reversed_by: str | None
    rejection_reason: str | None


class CompensationIn(BaseModel):
    kind: Literal["receivable", "payable"] = "receivable"
    party_id: str
    compensation_date: date | None = Field(default=None, description="Por omissão, hoje")
    notes: str | None = Field(default=None, max_length=300)
    documents: list[AllocationIn] = Field(
        min_length=2, max_length=200,
        description="Facturas e notas de crédito, todas com valor positivo. A soma de umas tem de igualar a das outras")


class CompensationLineOut(ORMModel):
    open_item_id: str
    source_doc_number: str | None
    amount: Decimal  # negativo na nota de crédito


class CompensationOut(ORMModel):
    id: str
    doc_number: str | None
    kind: str
    party_id: str
    party_name: str | None
    compensation_date: date
    currency: str
    amount: Decimal
    status: str
    notes: str | None
    reversal_date: date | None
    reversal_reason: str | None
    lines: list[CompensationLineOut]


class PromiseIn(BaseModel):
    open_item_id: str = Field(description="Factura do cliente (documento em aberto)")
    promised_date: date
    amount: Amount
    contact: str | None = Field(default=None, max_length=200, description="Quem prometeu")
    notes: str | None = Field(default=None, max_length=300)


class PromiseOut(BaseModel):
    id: str
    customer_id: str
    customer_name: str | None
    open_item_id: str
    source_doc_number: str | None
    currency: str
    made_on: date
    promised_date: date
    amount: Decimal
    missing: Decimal
    status: Literal["pending", "kept", "broken", "cancelled"]
    contact: str | None
    notes: str | None
    cancel_reason: str | None


class PartyBalanceOut(BaseModel):
    party_id: str
    party_name: str | None
    open_count: int
    balance: Decimal
    overdue: Decimal


# ---------- Cobranças ----------
class AgingBuckets(BaseModel):
    not_due: Decimal
    d_1_30: Decimal
    d_31_60: Decimal
    d_61_90: Decimal
    d_90_plus: Decimal


class AgingRowOut(BaseModel):
    party_id: str
    party_name: str | None
    currency: str | None = None  # preenchido (moeda base) quando os valores são convertidos (in_base)
    total: Decimal
    overdue: Decimal
    overdue_count: int
    max_days: int
    oldest_due: date | None
    buckets: AgingBuckets


class ReminderGenerateIn(BaseModel):
    as_of: date | None = None
    min_days: int = Field(default=1, ge=0)
    channel: Literal["email", "whatsapp", "phone", "other"] = "email"


class ReminderOut(ORMModel):
    id: str
    customer_id: str
    customer_name: str | None
    as_of: date
    level: int
    amount_overdue: Decimal
    oldest_due_date: date | None
    max_days_overdue: int
    open_items_count: int
    channel: str
    status: str
    notes: str | None


# ---------- Extracto de conta ----------
class StatementEntryOut(BaseModel):
    date: date
    doc_type: str
    doc_number: str | None
    source_id: str
    description: str
    due_date: date | None
    debit: Decimal
    credit: Decimal
    balance: Decimal


class StatementCurrencyOut(BaseModel):
    currency: str
    opening_balance: Decimal
    total_debit: Decimal
    total_credit: Decimal
    closing_balance: Decimal
    lines: list[StatementEntryOut]


class AccountStatementOut(BaseModel):
    kind: str
    party_id: str
    party_code: str
    party_name: str
    party_nif: str | None
    date_from: date
    date_to: date
    currencies: list[StatementCurrencyOut]
