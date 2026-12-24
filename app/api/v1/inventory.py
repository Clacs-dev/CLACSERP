from datetime import date

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.core.errors import AppError
from app.models import (
    Item,
    PhysicalCount,
    Customer,
    CustomerReturn,
    GoodsReceipt,
    ItemLocation,
    LotBalance,
    PurchaseReturn,
    SalesDocument,
    StockBalance,
    StockLevel,
    StockLot,
    StockMovement,
    StockMovementLine,
    StockMovementLot,
    StockReservation,
    StockTransfer,
    StorageLocation,
    Supplier,
    Warehouse,
)
from app.schemas.common import Page
from app.schemas.inventory import (
    CostLayerOut,
    CountIn,
    CountOut,
    CountRecordIn,
    ExpiryAlertOut,
    LocationDefaultIn,
    LocationDefaultOut,
    LocationIn,
    LocationOut,
    LocationStockOut,
    LotExpiryIn,
    LotReasonIn,
    LotTraceOut,
    MovementIn,
    MovementOut,
    ReasonIn,
    RelocationsIn,
    ReplenishmentOut,
    ReservationOut,
    StockBalanceOut,
    StockLevelOut,
    StockLevelsIn,
    StockLotOut,
    TransferIn,
    TransferOut,
    ValuationIn,
    ValuationOut,
    WarehouseIn,
    WarehouseOut,
)
from app.services import inventory as svc
from app.services import lots as lots_svc
from app.services import locations, replenishment, valuation
from app.services.lookup import ensure_unique_code, get_in_company

router = APIRouter(prefix="/inventory", tags=["Inventários"])

READ = require_permission("inventory.read")
WH_WRITE = require_permission("inventory.warehouses.write")
MOV_WRITE = require_permission("inventory.movements.write")
MOV_CONFIRM = require_permission("inventory.movements.confirm")
TRF_WRITE = require_permission("inventory.transfers.write")
LEVEL_WRITE = require_permission("inventory.levels.write")
COUNT_WRITE = require_permission("inventory.counts.write")
VAL_WRITE = require_permission("inventory.valuation.write")


# ---------------------------------------------------------------------------
# Armazéns
# ---------------------------------------------------------------------------
@router.get("/warehouses", response_model=list[WarehouseOut], summary="Listar armazéns")
def list_warehouses(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return db.scalars(
        select(Warehouse).where(Warehouse.company_id == ctx.company.id).order_by(Warehouse.code)
    ).all()


@router.post("/warehouses", response_model=WarehouseOut, status_code=status.HTTP_201_CREATED, summary="Criar armazém")
def create_warehouse(data: WarehouseIn, ctx: CompanyContext = Depends(WH_WRITE), db: Session = Depends(get_db)):
    ensure_unique_code(db, Warehouse, ctx.company.id, data.code, "armazém")
    if data.is_default:
        _clear_default(db, ctx)
    wh = Warehouse(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id,
        **data.model_dump(),
    )
    db.add(wh)
    db.commit()
    db.refresh(wh)
    return wh


@router.patch("/warehouses/{warehouse_id}", response_model=WarehouseOut, summary="Editar armazém")
def update_warehouse(warehouse_id: str, data: WarehouseIn, ctx: CompanyContext = Depends(WH_WRITE), db: Session = Depends(get_db)):
    wh = get_in_company(db, Warehouse, warehouse_id, ctx.company.id, "Armazém")
    ensure_unique_code(db, Warehouse, ctx.company.id, data.code, "armazém", exclude_id=wh.id)
    if data.is_default and not wh.is_default:
        _clear_default(db, ctx)
    for field, value in data.model_dump().items():
        setattr(wh, field, value)
    wh.updated_by = ctx.user.id
    db.commit()
    db.refresh(wh)
    return wh


def _clear_default(db: Session, ctx: CompanyContext) -> None:
    for wh in db.scalars(select(Warehouse).where(Warehouse.company_id == ctx.company.id, Warehouse.is_default.is_(True))):
        wh.is_default = False


# ---------------------------------------------------------------------------
# Existências e Kardex
# ---------------------------------------------------------------------------
@router.get("/stock", response_model=list[StockBalanceOut], summary="Existências por armazém (com disponível)")
def list_stock(
    warehouse_id: str | None = None,
    item_id: str | None = None,
    ctx: CompanyContext = Depends(READ),
    db: Session = Depends(get_db),
):
    query = select(StockBalance).where(StockBalance.company_id == ctx.company.id)
    if warehouse_id:
        query = query.where(StockBalance.warehouse_id == warehouse_id)
    if item_id:
        query = query.where(StockBalance.item_id == item_id)
    balances = db.scalars(query).all()
    unusable = lots_svc.unusable(db, ctx.company.id, warehouse_id, item_id)
    held = {b.id: unusable.get((b.warehouse_id, b.item_id), svc.ZERO) for b in balances}
    return [
        StockBalanceOut(
            id=b.id, warehouse_id=b.warehouse_id, item_id=b.item_id, quantity=b.quantity,
            reserved=b.reserved, avg_cost=b.avg_cost, unusable=held[b.id],
            available=svc.available(b, held[b.id]),
        )
        for b in balances
    ]


@router.get("/stock/kardex", summary="Kardex: movimentos confirmados de um artigo")
def kardex(
    item_id: str,
    warehouse_id: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    ctx: CompanyContext = Depends(READ),
    db: Session = Depends(get_db),
):
    get_in_company(db, Item, item_id, ctx.company.id, "Artigo", "item_id")
    query = (
        select(StockMovement, StockMovementLine)
        .join(StockMovementLine, StockMovementLine.movement_id == StockMovement.id)
        .where(
            StockMovement.company_id == ctx.company.id,
            StockMovement.status == "confirmed",
            StockMovementLine.item_id == item_id,
        )
    )
    if warehouse_id:
        query = query.where(StockMovement.warehouse_id == warehouse_id)
    if date_from:
        query = query.where(StockMovement.movement_date >= date_from)
    if date_to:
        query = query.where(StockMovement.movement_date <= date_to)
    rows = db.execute(query.order_by(StockMovement.movement_date, StockMovement.created_at)).all()
    return [
        {
            "movement_id": m.id, "doc_number": m.doc_number, "movement_type": m.movement_type,
            "warehouse_id": m.warehouse_id, "date": m.movement_date.isoformat(), "source_ref": m.source_ref,
            "direction": ln.direction, "quantity": str(ln.quantity), "unit_cost": str(ln.unit_cost),
            "lots": ln.lots, "locations": ln.locations,
        }
        for m, ln in rows
    ]


# ---------------------------------------------------------------------------
# Custeio (custo médio ou FIFO)
# ---------------------------------------------------------------------------
@router.get("/valuation", response_model=ValuationOut, summary="Método de custeio e valor do stock por armazém")
def get_valuation(warehouse_id: str | None = None, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return valuation.report(db, ctx.company, warehouse_id)


@router.put("/valuation", response_model=ValuationOut, summary="Mudar o método de custeio, daqui para a frente")
def set_valuation(data: ValuationIn, ctx: CompanyContext = Depends(VAL_WRITE), db: Session = Depends(get_db)):
    valuation.set_method(db, ctx, data.method, data.reason)
    db.commit()
    return valuation.report(db, ctx.company)


@router.get("/valuation/layers", response_model=list[CostLayerOut], summary="Camadas FIFO de um artigo, da mais antiga à mais recente")
def list_layers(item_id: str, warehouse_id: str | None = None, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return valuation.layers_of(db, ctx.company, item_id, warehouse_id)


# ---------------------------------------------------------------------------
# Localizações dentro do armazém
# ---------------------------------------------------------------------------
@router.get("/locations", response_model=list[LocationOut], summary="Listar localizações")
def list_locations(warehouse_id: str | None = None, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    query = select(StorageLocation).where(StorageLocation.company_id == ctx.company.id)
    if warehouse_id:
        query = query.where(StorageLocation.warehouse_id == warehouse_id)
    return db.scalars(query.order_by(StorageLocation.warehouse_id, StorageLocation.code)).all()


@router.post("/locations", response_model=LocationOut, status_code=status.HTTP_201_CREATED, summary="Criar localização")
def create_location(data: LocationIn, ctx: CompanyContext = Depends(WH_WRITE), db: Session = Depends(get_db)):
    location = locations.save(db, ctx, None, data)
    db.commit()
    return location


@router.get("/locations/stock", response_model=list[LocationStockOut],
            summary="Existências por localização (sem localização = por arrumar)")
def location_stock(warehouse_id: str | None = None, item_id: str | None = None, location_id: str | None = None,
                   ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return locations.stock_map(db, ctx.company.id, warehouse_id, item_id, location_id)


@router.post("/locations/moves", response_model=list[LocationStockOut], summary="Arrumar ou mudar artigos de localização")
def relocate(data: RelocationsIn, ctx: CompanyContext = Depends(MOV_WRITE), db: Session = Depends(get_db)):
    locations.relocate(db, ctx, data.moves)
    db.commit()
    touched = {(m.warehouse_id, m.item_id) for m in data.moves}
    return [r for wh, item in sorted(touched) for r in locations.stock_map(db, ctx.company.id, wh, item)]


@router.get("/locations/defaults", response_model=list[LocationDefaultOut], summary="Localização habitual dos artigos")
def list_location_defaults(warehouse_id: str | None = None, item_id: str | None = None,
                           ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    query = select(ItemLocation).where(ItemLocation.company_id == ctx.company.id)
    if warehouse_id:
        query = query.where(ItemLocation.warehouse_id == warehouse_id)
    if item_id:
        query = query.where(ItemLocation.item_id == item_id)
    return db.scalars(query).all()


@router.put("/locations/defaults", response_model=LocationDefaultOut | None, summary="Definir a localização habitual de um artigo")
def set_location_default(data: LocationDefaultIn, ctx: CompanyContext = Depends(WH_WRITE), db: Session = Depends(get_db)):
    row = locations.set_default(db, ctx, data)
    db.commit()
    return row


@router.patch("/locations/{location_id}", response_model=LocationOut, summary="Editar ou desactivar localização")
def update_location(location_id: str, data: LocationIn, ctx: CompanyContext = Depends(WH_WRITE), db: Session = Depends(get_db)):
    location = locations.save(db, ctx, get_in_company(db, StorageLocation, location_id, ctx.company.id, "Localização"), data)
    db.commit()
    return location


# ---------------------------------------------------------------------------
# Stock mínimo e reposição
# ---------------------------------------------------------------------------
@router.get("/stock-levels", response_model=list[StockLevelOut], summary="Stock mínimo por artigo e armazém")
def list_levels(warehouse_id: str | None = None, item_id: str | None = None,
                ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    query = select(StockLevel).where(StockLevel.company_id == ctx.company.id)
    if warehouse_id:
        query = query.where(StockLevel.warehouse_id == warehouse_id)
    if item_id:
        query = query.where(StockLevel.item_id == item_id)
    return db.scalars(query.order_by(StockLevel.created_at)).all()


@router.put("/stock-levels", response_model=list[StockLevelOut],
            summary="Definir mínimos (cria ou actualiza os indicados; não mexe nos outros)")
def set_levels(data: StockLevelsIn, ctx: CompanyContext = Depends(LEVEL_WRITE), db: Session = Depends(get_db)):
    levels = replenishment.set_levels(db, ctx, data.levels)
    db.commit()
    return levels


@router.delete("/stock-levels/{level_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Deixar de controlar o mínimo")
def delete_level(level_id: str, ctx: CompanyContext = Depends(LEVEL_WRITE), db: Session = Depends(get_db)):
    replenishment.delete_level(db, ctx, get_in_company(db, StockLevel, level_id, ctx.company.id, "Stock mínimo"))
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/replenishment", response_model=list[ReplenishmentOut],
            summary="Artigos no mínimo ou abaixo, com o que já vem a caminho e a quantidade a encomendar")
def list_replenishment(
    warehouse_id: str | None = None,
    only_low: bool = Query(True, description="False: todos os artigos com mínimo definido"),
    ctx: CompanyContext = Depends(READ),
    db: Session = Depends(get_db),
):
    return replenishment.status(db, ctx.company.id, warehouse_id, only_low=only_low)


# ---------------------------------------------------------------------------
# Lotes, números de série e validades
# ---------------------------------------------------------------------------
def _lot(db: Session, ctx: CompanyContext, lot_id: str) -> StockLot:
    return get_in_company(db, StockLot, lot_id, ctx.company.id, "Lote")


def _lots_out(db: Session, lots: list[StockLot]) -> list[StockLotOut]:
    ids = [lot.id for lot in lots]
    codes = dict(db.execute(select(Item.id, Item.code).where(Item.id.in_({lot.item_id for lot in lots}))).all())
    where: dict[str, list] = {}
    for b in db.scalars(select(LotBalance).where(LotBalance.lot_id.in_(ids), LotBalance.quantity > 0)):
        where.setdefault(b.lot_id, []).append({"warehouse_id": b.warehouse_id, "quantity": b.quantity})
    return [
        StockLotOut(
            id=lot.id, item_id=lot.item_id, item_code=codes[lot.item_id], code=lot.code, expiry_date=lot.expiry_date,
            manufactured_on=lot.manufactured_on, status=lot.status, block_reason=lot.block_reason,
            expired=bool(lot.expiry_date and lot.expiry_date < today()),
            quantity=sum((w["quantity"] for w in where.get(lot.id, [])), svc.ZERO), warehouses=where.get(lot.id, []),
        )
        for lot in lots
    ]


@router.get("/lots", response_model=Page[StockLotOut], summary="Lotes e números de série, com o saldo por armazém")
def list_lots(
    item_id: str | None = None,
    warehouse_id: str | None = None,
    code: str | None = Query(None, description="Código exacto do lote ou número de série"),
    status_: str | None = Query(None, alias="status"),
    in_stock: bool = Query(True, description="Só os que têm stock"),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ),
    db: Session = Depends(get_db),
):
    query = select(StockLot).where(StockLot.company_id == ctx.company.id)
    if item_id:
        query = query.where(StockLot.item_id == item_id)
    if code:
        query = query.where(StockLot.code == code)
    if status_:
        query = query.where(StockLot.status == status_)
    if in_stock or warehouse_id:
        held = select(LotBalance.lot_id).where(LotBalance.company_id == ctx.company.id, LotBalance.quantity > 0)
        if warehouse_id:
            held = held.where(LotBalance.warehouse_id == warehouse_id)
        query = query.where(StockLot.id.in_(held))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(StockLot.expiry_date.is_(None), StockLot.expiry_date, StockLot.code)
                      .offset((page - 1) * size).limit(size)).all()
    return Page(items=_lots_out(db, rows), total=total, page=page, size=size)


@router.get("/lots/expiring", response_model=list[ExpiryAlertOut], summary="Lotes com stock expirados ou a expirar")
def expiring_lots(
    days: int | None = Query(None, ge=0, le=3650, description="Omitido: o prazo de aviso de cada artigo"),
    warehouse_id: str | None = None,
    ctx: CompanyContext = Depends(READ),
    db: Session = Depends(get_db),
):
    return lots_svc.expiry_alerts(db, ctx.company.id, days, warehouse_id)


@router.get("/lots/{lot_id}", response_model=LotTraceOut, summary="Rasto do lote: de que fornecedor veio e a que clientes foi")
def trace_lot(lot_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    lot = _lot(db, ctx, lot_id)
    rows = db.execute(
        select(StockMovement, StockMovementLine, StockMovementLot.quantity)
        .join(StockMovementLine, StockMovementLine.movement_id == StockMovement.id)
        .join(StockMovementLot, StockMovementLot.movement_line_id == StockMovementLine.id)
        .where(StockMovementLot.lot_id == lot.id, StockMovement.company_id == ctx.company.id)
        .order_by(StockMovement.confirmed_at, StockMovement.created_at, StockMovementLine.direction)
    ).all()
    sources = {m.source_document_id for m, _, _ in rows if m.source_document_id}
    party: dict[str, tuple] = {}
    for doc in db.scalars(select(SalesDocument).where(SalesDocument.id.in_(sources))):
        party[doc.id] = ("customer", doc.customer_id, doc.customer_name)
    for ret in db.scalars(select(CustomerReturn).where(CustomerReturn.id.in_(sources))):
        party[ret.id] = ("customer", ret.customer_id, ret.customer_name)
    for model in (GoodsReceipt, PurchaseReturn):
        for doc_id, sid, name in db.execute(select(model.id, Supplier.id, Supplier.legal_name).join(
                Supplier, Supplier.id == model.supplier_id).where(model.id.in_(sources))):
            party[doc_id] = ("supplier", sid, name)
    return {
        "lot": _lots_out(db, [lot])[0],
        "movements": [
            {
                "movement_id": m.id, "doc_number": m.doc_number, "date": m.movement_date, "movement_type": m.movement_type,
                "source_type": m.source_type, "source_ref": m.source_ref, "source_document_id": m.source_document_id,
                "warehouse_id": m.warehouse_id, "direction": ln.direction, "quantity": qty,
                **dict(zip(("party_type", "party_id", "party_name"), party.get(m.source_document_id, (None, None, None)))),
            }
            for m, ln, qty in rows
        ],
    }


def _lot_action(db: Session, lot: StockLot) -> StockLotOut:
    db.commit()
    db.refresh(lot)
    return _lots_out(db, [lot])[0]


@router.post("/lots/{lot_id}/block", response_model=StockLotOut, summary="Bloquear lote (quarentena, recolha): deixa de se vender")
def block_lot(lot_id: str, data: LotReasonIn, ctx: CompanyContext = Depends(MOV_CONFIRM), db: Session = Depends(get_db)):
    return _lot_action(db, lots_svc.set_blocked(db, ctx, _lot(db, ctx, lot_id), True, data.reason))


@router.post("/lots/{lot_id}/unblock", response_model=StockLotOut, summary="Desbloquear lote")
def unblock_lot(lot_id: str, data: LotReasonIn, ctx: CompanyContext = Depends(MOV_CONFIRM), db: Session = Depends(get_db)):
    return _lot_action(db, lots_svc.set_blocked(db, ctx, _lot(db, ctx, lot_id), False, data.reason))


@router.patch("/lots/{lot_id}/expiry", response_model=StockLotOut, summary="Corrigir a validade do lote (com motivo)")
def correct_lot_expiry(lot_id: str, data: LotExpiryIn, ctx: CompanyContext = Depends(MOV_CONFIRM), db: Session = Depends(get_db)):
    return _lot_action(db, lots_svc.correct_expiry(db, ctx, _lot(db, ctx, lot_id), data.expiry_date, data.reason))


# ---------------------------------------------------------------------------
# Movimentos
# ---------------------------------------------------------------------------
def _movement(db: Session, ctx: CompanyContext, mov_id: str) -> StockMovement:
    return get_in_company(db, StockMovement, mov_id, ctx.company.id, "Movimento")


@router.get("/movements", response_model=Page[MovementOut], summary="Listar movimentos de stock")
def list_movements(
    warehouse_id: str | None = None,
    movement_type: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ),
    db: Session = Depends(get_db),
):
    query = select(StockMovement).where(StockMovement.company_id == ctx.company.id)
    if warehouse_id:
        query = query.where(StockMovement.warehouse_id == warehouse_id)
    if movement_type:
        query = query.where(StockMovement.movement_type == movement_type)
    if status_:
        query = query.where(StockMovement.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    items = db.scalars(
        query.order_by(StockMovement.created_at.desc()).offset((page - 1) * size).limit(size)
    ).all()
    return Page(items=items, total=total, page=page, size=size)


@router.get("/movements/{mov_id}", response_model=MovementOut, summary="Consultar movimento")
def get_movement(mov_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _movement(db, ctx, mov_id)


@router.post("/movements", response_model=MovementOut, status_code=status.HTTP_201_CREATED,
             summary="Registar movimento manual (rascunho)")
def create_movement(data: MovementIn, ctx: CompanyContext = Depends(MOV_WRITE), db: Session = Depends(get_db)):
    mov = svc.create_movement(db, ctx, data)
    db.commit()
    db.refresh(mov)
    return mov


@router.post("/movements/{mov_id}/confirm", response_model=MovementOut,
             summary="Confirmar movimento (afecta os saldos; idempotente)")
def confirm_movement(mov_id: str, ctx: CompanyContext = Depends(MOV_CONFIRM), db: Session = Depends(get_db)):
    mov = svc.confirm_movement(db, ctx, _movement(db, ctx, mov_id))
    db.commit()
    db.refresh(mov)
    return mov


@router.post("/movements/{mov_id}/cancel", response_model=MovementOut, summary="Anular movimento em rascunho")
def cancel_movement(mov_id: str, data: ReasonIn, ctx: CompanyContext = Depends(MOV_CONFIRM), db: Session = Depends(get_db)):
    mov = svc.cancel_movement(db, ctx, _movement(db, ctx, mov_id), data.reason)
    db.commit()
    db.refresh(mov)
    return mov


# ---------------------------------------------------------------------------
# Transferências
# ---------------------------------------------------------------------------
def _transfer(db: Session, ctx: CompanyContext, tid: str) -> StockTransfer:
    return get_in_company(db, StockTransfer, tid, ctx.company.id, "Transferência")


@router.get("/transfers", response_model=Page[TransferOut], summary="Listar transferências")
def list_transfers(
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ),
    db: Session = Depends(get_db),
):
    query = select(StockTransfer).where(StockTransfer.company_id == ctx.company.id)
    if status_:
        query = query.where(StockTransfer.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    items = db.scalars(
        query.order_by(StockTransfer.created_at.desc()).offset((page - 1) * size).limit(size)
    ).all()
    return Page(items=items, total=total, page=page, size=size)


@router.get("/transfers/{tid}", response_model=TransferOut, summary="Consultar transferência")
def get_transfer(tid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _transfer(db, ctx, tid)


@router.post("/transfers", response_model=TransferOut, status_code=status.HTTP_201_CREATED, summary="Criar transferência (rascunho)")
def create_transfer(data: TransferIn, ctx: CompanyContext = Depends(TRF_WRITE), db: Session = Depends(get_db)):
    transfer = svc.create_transfer(db, ctx, data)
    db.commit()
    db.refresh(transfer)
    return transfer


@router.post("/transfers/{tid}/dispatch", response_model=TransferOut,
             summary="Expedir: o stock sai da origem para o trânsito")
def dispatch_transfer(tid: str, ctx: CompanyContext = Depends(TRF_WRITE), db: Session = Depends(get_db)):
    transfer = svc.dispatch_transfer(db, ctx, _transfer(db, ctx, tid))
    db.commit()
    db.refresh(transfer)
    return transfer


@router.post("/transfers/{tid}/receive", response_model=TransferOut,
             summary="Receber: o stock entra no destino")
def receive_transfer(tid: str, ctx: CompanyContext = Depends(TRF_WRITE), db: Session = Depends(get_db)):
    transfer = svc.receive_transfer(db, ctx, _transfer(db, ctx, tid))
    db.commit()
    db.refresh(transfer)
    return transfer


@router.post("/transfers/{tid}/cancel", response_model=TransferOut, summary="Anular transferência em rascunho")
def cancel_transfer(tid: str, data: ReasonIn, ctx: CompanyContext = Depends(TRF_WRITE), db: Session = Depends(get_db)):
    transfer = svc.cancel_transfer(db, ctx, _transfer(db, ctx, tid), data.reason)
    db.commit()
    db.refresh(transfer)
    return transfer


# ---------------------------------------------------------------------------
# Reservas
# ---------------------------------------------------------------------------
@router.get("/reservations", response_model=list[ReservationOut], summary="Listar reservas de stock")
def list_reservations(
    status_: str | None = Query("active", alias="status"),
    item_id: str | None = None,
    ctx: CompanyContext = Depends(READ),
    db: Session = Depends(get_db),
):
    query = select(StockReservation).where(StockReservation.company_id == ctx.company.id)
    if status_:
        query = query.where(StockReservation.status == status_)
    if item_id:
        query = query.where(StockReservation.item_id == item_id)
    return db.scalars(query.order_by(StockReservation.created_at.desc())).all()


# ---------------------------------------------------------------------------
# Inventário físico (contagens)
# ---------------------------------------------------------------------------
def _count(db: Session, ctx: CompanyContext, cid: str) -> PhysicalCount:
    return get_in_company(db, PhysicalCount, cid, ctx.company.id, "Contagem")


@router.get("/counts", response_model=Page[CountOut], summary="Listar contagens de inventário")
def list_counts(
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(PhysicalCount).where(PhysicalCount.company_id == ctx.company.id)
    if status_:
        query = query.where(PhysicalCount.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(PhysicalCount.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.get("/counts/{cid}", response_model=CountOut, summary="Consultar contagem")
def get_count(cid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _count(db, ctx, cid)


@router.post("/counts", response_model=CountOut, status_code=status.HTTP_201_CREATED,
             summary="Abrir contagem (fotografa o stock do sistema, sem o alterar)")
def create_count(data: CountIn, ctx: CompanyContext = Depends(COUNT_WRITE), db: Session = Depends(get_db)):
    count = svc.create_count(db, ctx, data)
    db.commit()
    db.refresh(count)
    return count


@router.post("/counts/{cid}/record", response_model=CountOut, summary="Registar quantidades contadas")
def record_counts(cid: str, data: CountRecordIn, ctx: CompanyContext = Depends(COUNT_WRITE), db: Session = Depends(get_db)):
    count = svc.record_counts(db, ctx, _count(db, ctx, cid), data.counts)
    db.commit()
    db.refresh(count)
    return count


@router.post("/counts/{cid}/approve", response_model=CountOut,
             summary="Aprovar (por quem não contou): gera o movimento de acerto e actualiza o stock")
def approve_count(cid: str, ctx: CompanyContext = Depends(COUNT_WRITE), db: Session = Depends(get_db)):
    count = svc.approve_count(db, ctx, _count(db, ctx, cid))
    db.commit()
    db.refresh(count)
    return count


@router.post("/counts/{cid}/cancel", response_model=CountOut, summary="Anular contagem")
def cancel_count(cid: str, data: ReasonIn, ctx: CompanyContext = Depends(COUNT_WRITE), db: Session = Depends(get_db)):
    count = svc.cancel_count(db, ctx, _count(db, ctx, cid), data.reason)
    db.commit()
    db.refresh(count)
    return count
