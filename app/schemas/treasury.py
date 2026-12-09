from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field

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


class PositionOut(BaseModel):
    currency: str
    accounts: int
    balance: Decimal


class ReasonIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)
