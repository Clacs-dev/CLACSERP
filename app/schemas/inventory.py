from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from app.schemas.common import ORMModel
from app.schemas.lots import LotIn, LotOut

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
    unusable: Decimal  # em lotes expirados ou bloqueados
    available: Decimal  # físico − reservado − não utilizável


# ---------- Lotes e números de série ----------
class LotWarehouseOut(BaseModel):
    warehouse_id: str
    quantity: Decimal


class StockLotOut(BaseModel):
    id: str
    item_id: str
    item_code: str
    code: str
    expiry_date: date | None
    manufactured_on: date | None
    status: str
    block_reason: str | None
    expired: bool
    quantity: Decimal
    warehouses: list[LotWarehouseOut]


class LotReasonIn(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


class LotExpiryIn(LotReasonIn):
    expiry_date: date


class LotTraceRow(BaseModel):
    movement_id: str
    doc_number: str | None
    date: date
    movement_type: str
    source_type: str
    source_ref: str | None
    source_document_id: str | None
    warehouse_id: str
    direction: int
    quantity: Decimal
    party_type: str | None  # customer, supplier
    party_id: str | None
    party_name: str | None


class LotTraceOut(BaseModel):
    lot: StockLotOut
    movements: list[LotTraceRow]


class ExpiryAlertOut(BaseModel):
    lot_id: str
    code: str
    item_id: str
    item_code: str
    description: str
    warehouse_id: str
    quantity: Decimal
    value: Decimal
    expiry_date: date
    days_left: int
    expired: bool
    status: str


# ---------- Stock mínimo e reposição ----------
class StockLevelIn(BaseModel):
    warehouse_id: str
    item_id: str
    min_quantity: Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=4)]
    max_quantity: Qty = Field(description="Nível a repor; superior ao mínimo")


class StockLevelsIn(BaseModel):
    levels: list[StockLevelIn] = Field(min_length=1, max_length=1000)


class StockLevelOut(ORMModel):
    id: str
    warehouse_id: str
    item_id: str
    min_quantity: Decimal
    max_quantity: Decimal


class ReplenishmentOut(BaseModel):
    warehouse_id: str
    warehouse_code: str
    item_id: str
    item_code: str
    description: str
    min_quantity: Decimal
    max_quantity: Decimal
    available: Decimal
    ordered: Decimal
    in_transit: Decimal
    requested: Decimal
    projected: Decimal
    suggested_quantity: Decimal
    low: bool
    out_of_stock: bool
    available_elsewhere: Decimal
    last_supplier_id: str | None
    last_supplier_name: str | None
    estimated_price: Decimal


# ---------- Movimentos ----------
class LocationQtyIn(BaseModel):
    code: Code
    quantity: Qty


class LocationQtyOut(BaseModel):
    code: str
    quantity: Decimal


class MovementLineIn(BaseModel):
    item_id: str
    quantity: Qty
    unit_cost: Cost | None = None
    lots: list[LotIn] = Field(default=[], max_length=1000)
    locations: list[LocationQtyIn] = Field(default=[], max_length=200, description="Omitido: localização habitual do artigo")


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
    lots: list[LotOut] | None = None
    locations: list[LocationQtyOut] | None = None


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
    lots: list[LotIn] = Field(default=[], max_length=1000)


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
    lots: list[LotOut] | None = None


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
    lots: list[LotIn] = Field(default=[], max_length=1000)


class CountRecordIn(BaseModel):
    counts: list[CountEntryIn] = Field(min_length=1)


class CountLineOut(ORMModel):
    id: str
    item_id: str
    system_qty: Decimal
    counted_qty: Decimal | None
    counted_by: str | None
    difference: Decimal
    system_lots: list[LotOut] | None = None
    lots: list[LotOut] | None = None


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


# ---------- Localizações ----------
class LocationIn(BaseModel):
    warehouse_id: str
    code: Code
    name: str | None = Field(default=None, max_length=100)
    status: Literal["active", "inactive"] = "active"


class LocationOut(ORMModel):
    id: str
    warehouse_id: str
    code: str
    name: str | None
    status: str


class LocationDefaultIn(BaseModel):
    warehouse_id: str
    item_id: str
    location_id: str | None = Field(default=None, description="Omitido: o artigo deixa de ter localização habitual")


class LocationDefaultOut(ORMModel):
    warehouse_id: str
    item_id: str
    location_id: str


class RelocationIn(BaseModel):
    warehouse_id: str
    item_id: str
    lot: str | None = Field(default=None, max_length=60)
    from_location_id: str | None = Field(default=None, description="Omitido: do que está por arrumar")
    to_location_id: str | None = Field(default=None, description="Omitido: volta a ficar por arrumar")
    quantity: Qty


class RelocationsIn(BaseModel):
    moves: list[RelocationIn] = Field(min_length=1, max_length=500)


class LocationStockOut(BaseModel):
    warehouse_id: str
    location_id: str | None  # vazio = por arrumar
    location_code: str | None
    item_id: str
    item_code: str
    description: str
    lot: str | None
    quantity: Decimal


# ---------- Custeio ----------
class ValuationIn(BaseModel):
    method: Literal["average", "fifo"]
    reason: str = Field(min_length=3, max_length=300)


class ValuationWarehouseOut(BaseModel):
    warehouse_id: str
    warehouse_code: str
    value: Decimal


class ValuationOut(BaseModel):
    method: str
    total: Decimal
    warehouses: list[ValuationWarehouseOut]


class CostLayerOut(BaseModel):
    warehouse_id: str
    received_on: date | None
    quantity: Decimal
    unit_cost: Decimal
