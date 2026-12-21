from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from app.schemas.common import ORMModel

Code = Annotated[str, Field(min_length=1, max_length=30, pattern=r"^[A-Za-z0-9_.\-]+$")]
Qty = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=4)]
Cost = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=4)]


# ---------- Armazéns ----------
class WarehouseIn(BaseModel):
    code: Code
    name: str = Field(min_length=1, max_length=100)
    is_default: bool = False
    is_transit: bool = False
    status: Literal["active", "inactive"] = "active"


class WarehouseOut(ORMModel):
    id: str
    code: str
    name: str
    is_default: bool
    is_transit: bool
    status: str


# ---------- Existências ----------
class StockBalanceOut(ORMModel):
    id: str
    warehouse_id: str
    item_id: str
    quantity: Decimal
    reserved: Decimal
    avg_cost: Decimal
    available: Decimal


# ---------- Movimentos ----------
class MovementLineIn(BaseModel):
    item_id: str
    quantity: Qty
    unit_cost: Cost | None = None


class MovementIn(BaseModel):
    movement_type: Literal["in", "out", "adjustment_in", "adjustment_out"]
    warehouse_id: str
    movement_date: date | None = None
    reason: str | None = Field(default=None, max_length=300)
    lines: list[MovementLineIn] = Field(min_length=1)


class MovementLineOut(ORMModel):
    id: str
    item_id: str
    direction: int
    quantity: Decimal
    unit_cost: Decimal


class MovementOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    movement_type: str
    status: str
    warehouse_id: str
    movement_date: date
    reason: str | None
    source_type: str
    source_document_id: str | None
    source_ref: str | None
    confirmed_at: datetime | None
    lines: list[MovementLineOut]


# ---------- Transferências ----------
class TransferLineIn(BaseModel):
    item_id: str
    quantity: Qty


class TransferIn(BaseModel):
    source_warehouse_id: str
    dest_warehouse_id: str
    transfer_date: date | None = None
    reason: str | None = Field(default=None, max_length=300)
    lines: list[TransferLineIn] = Field(min_length=1)


class TransferLineOut(ORMModel):
    id: str
    item_id: str
    quantity: Decimal
    unit_cost: Decimal


class TransferOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    source_warehouse_id: str
    dest_warehouse_id: str
    status: str
    transfer_date: date
    reason: str | None
    dispatched_at: datetime | None
    received_at: datetime | None
    lines: list[TransferLineOut]


class ReservationOut(ORMModel):
    id: str
    warehouse_id: str
    item_id: str
    quantity: Decimal
    status: str
    source_document_id: str | None
    source_ref: str | None


class ReasonIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


# ---------- Inventário físico (contagens) ----------
class CountIn(BaseModel):
    warehouse_id: str
    count_date: date | None = None
    notes: str | None = Field(default=None, max_length=300)
    item_ids: list[str] = []  # vazio = todos os artigos com saldo no armazém


class CountEntryIn(BaseModel):
    item_id: str
    counted_qty: Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=4)]


class CountRecordIn(BaseModel):
    counts: list[CountEntryIn] = Field(min_length=1)


class CountLineOut(ORMModel):
    id: str
    item_id: str
    system_qty: Decimal
    counted_qty: Decimal | None
    counted_by: str | None
    difference: Decimal


class CountOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    warehouse_id: str
    status: str
    count_date: date
    notes: str | None
    adjustment_movement_id: str | None
    lines: list[CountLineOut]
