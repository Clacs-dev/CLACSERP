"""Localizações dentro do armazém (doc. mestre §8.1).

São opcionais e não mexem em quantidades nem em custos do armazém: dizem onde está o que já lá está. O que não tem
localização está «por arrumar». A soma das localizações nunca passa do saldo do armazém, porque todas as entradas
e saídas passam por `apply()`.

- Entrada: vai para a localização indicada na linha ou para a habitual do artigo; sem nenhuma, fica por arrumar.
- Saída: sai da localização indicada; sem indicação, primeiro da habitual, depois das outras por ordem de código e só
  no fim do que está por arrumar. A linha do movimento guarda de onde saiu, para quem vai buscar.
"""

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import Item, ItemLocation, LocationBalance, LotBalance, StockBalance, StockLot, StorageLocation, Warehouse
from app.models.base import utcnow
from app.services import audit
from app.services.lookup import get_in_company

ZERO = Decimal(0)


def _log(db: Session, ctx: CompanyContext, action: str, entity: str, entity_id: str, changes: dict | None) -> None:
    audit.record(db, action=action, entity=entity, entity_id=entity_id, tenant_id=ctx.company.tenant_id,
                 company_id=ctx.company.id, user_id=ctx.user.id, changes=changes)


def find(db: Session, warehouse_id: str, code: str) -> StorageLocation | None:
    return db.scalar(select(StorageLocation).where(StorageLocation.warehouse_id == warehouse_id, StorageLocation.code == code))


def _balances(db: Session, warehouse_id: str, item_id: str) -> list[LocationBalance]:
    return list(db.scalars(select(LocationBalance).where(
        LocationBalance.warehouse_id == warehouse_id, LocationBalance.item_id == item_id)))


# ---------------------------------------------------------------------------
# Cadastro
# ---------------------------------------------------------------------------
def save(db: Session, ctx: CompanyContext, location: StorageLocation | None, data) -> StorageLocation:
    wh = get_in_company(db, Warehouse, data.warehouse_id, ctx.company.id, "Armazém", "warehouse_id")
    if wh.is_transit:
        raise AppError("inventory.warehouse_transit", "O armazém de trânsito não tem localizações.", 422, "warehouse_id")
    if location is not None and location.warehouse_id != wh.id:
        raise AppError("inventory.location_warehouse", "Uma localização não muda de armazém.", 409, "warehouse_id")
    same = find(db, wh.id, data.code)
    if same is not None and same is not location:
        raise AppError("inventory.location_exists", f"Já existe a localização {data.code} neste armazém.", 409, "code")
    creating = location is None
    if creating:
        location = StorageLocation(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, warehouse_id=wh.id,
                                   status="active", created_by=ctx.user.id)
        db.add(location)
    elif data.status != "active" and db.scalar(select(LocationBalance.id).where(
            LocationBalance.location_id == location.id, LocationBalance.quantity > 0).limit(1)):
        raise AppError("inventory.location_in_use", "A localização ainda tem artigos: arrume-os noutro sítio primeiro.", 409, "status")
    location.code, location.name, location.status, location.updated_by = data.code, data.name, data.status, ctx.user.id
    db.flush()
    _log(db, ctx, "create" if creating else "update", "stock_location", location.id, {"code": location.code, "status": location.status})
    return location


def set_default(db: Session, ctx: CompanyContext, data) -> ItemLocation | None:
    """Define a localização habitual do artigo no armazém; sem `location_id`, deixa de ter."""
    wh = get_in_company(db, Warehouse, data.warehouse_id, ctx.company.id, "Armazém", "warehouse_id")
    item = get_in_company(db, Item, data.item_id, ctx.company.id, "Artigo", "item_id")
    row = db.scalar(select(ItemLocation).where(ItemLocation.warehouse_id == wh.id, ItemLocation.item_id == item.id))
    location = _usable(db, ctx, wh.id, data.location_id, "location_id") if data.location_id else None
    if location is None:
        if row is not None:
            db.delete(row)
    elif row is None:
        row = ItemLocation(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, warehouse_id=wh.id, item_id=item.id,
                           location_id=location.id)
        db.add(row)
    else:
        row.location_id = location.id
    db.flush()
    _log(db, ctx, "update", "item_location", item.id, {"warehouse": wh.code, "location": location.code if location else None})
    return row if location else None


def _usable(db: Session, ctx: CompanyContext, warehouse_id: str, location_id: str, field: str) -> StorageLocation:
    location = get_in_company(db, StorageLocation, location_id, ctx.company.id, "Localização", field)
    if location.warehouse_id != warehouse_id:
        raise AppError("inventory.location_warehouse", f"A localização {location.code} é de outro armazém.", 422, field)
    if location.status != "active":
        raise AppError("inventory.location_inactive", f"A localização {location.code} não está activa.", 422, field)
    return location


# ---------------------------------------------------------------------------
# Entradas e saídas do armazém
# ---------------------------------------------------------------------------
def check(db: Session, wh: Warehouse, item: Item, quantity: Decimal, picks: list | None, places, field: str) -> list[dict] | None:
    """Valida as localizações indicadas numa linha e devolve-as em formato guardável (None se não vierem)."""
    if not places:
        return None
    if len({p.code for p in places}) != len(places):
        raise AppError("inventory.location_repeated", f"{item.code}: há uma localização repetida.", 422, field)
    for p in places:
        location = find(db, wh.id, p.code)
        if location is None or location.status != "active":
            raise AppError("inventory.location_not_found", f"O armazém {wh.code} não tem a localização {p.code} activa.", 422, field)
    if sum((p.quantity for p in places), ZERO) != quantity:
        raise AppError("inventory.location_quantity", f"{item.code}: as localizações não somam a quantidade da linha.", 422, field)
    if len(places) > 1 and item.tracking != "none" and len(picks or []) != 1:
        raise AppError("inventory.location_lots", f"{item.code}: com várias localizações, use uma linha para cada lote.", 422, field)
    return [{"code": p.code, "quantity": str(p.quantity)} for p in places]


def _put(db: Session, balances: list[LocationBalance], location: StorageLocation, item: Item, lot_id: str | None, qty: Decimal) -> None:
    row = next((b for b in balances if b.location_id == location.id and b.lot_id == lot_id), None)
    if row is None:
        row = LocationBalance(tenant_id=item.tenant_id, company_id=item.company_id, warehouse_id=location.warehouse_id,
                              location_id=location.id, item_id=item.id, lot_id=lot_id, quantity=ZERO)
        db.add(row)
        balances.append(row)
    if row.quantity + qty < 0:
        raise AppError("inventory.location_insufficient",
                       f"{item.code}: na localização {location.code} há {row.quantity}, pedido {-qty}.", 409, "locations")
    row.quantity += qty


def apply(db: Session, item: Item, warehouse_id: str, line, places: list[dict] | None) -> None:
    """Reflecte nas localizações uma linha já aplicada ao saldo do armazém e aos lotes."""
    balances = _balances(db, warehouse_id, item.id)
    usual = db.scalar(select(StorageLocation).join(ItemLocation, ItemLocation.location_id == StorageLocation.id).where(
        ItemLocation.warehouse_id == warehouse_id, ItemLocation.item_id == item.id))
    if not (balances or usual or places):
        return
    parts = [(m.lot_id, m.quantity) for m in line.lot_moves] or [(None, line.quantity)]
    moved: dict[str, Decimal] = {}

    def put(location: StorageLocation, lot_id: str | None, qty: Decimal) -> None:
        _put(db, balances, location, item, lot_id, line.direction * qty)
        moved[location.code] = moved.get(location.code, ZERO) + qty

    if places:
        for p in places:
            location = find(db, warehouse_id, p["code"])
            if location is None or location.status != "active":
                raise AppError("inventory.location_not_found", f"A localização {p['code']} já não está activa.", 409, "locations")
            for lot_id, qty in parts:  # várias localizações só com um lote; vários lotes só com uma localização
                put(location, lot_id, Decimal(p["quantity"]) if len(parts) == 1 else qty)
    elif line.direction > 0:
        if usual is not None and usual.status == "active":
            for lot_id, qty in parts:
                put(usual, lot_id, qty)
    else:
        by_id = {x.id: x for x in db.scalars(select(StorageLocation).where(StorageLocation.id.in_([b.location_id for b in balances])))}
        order = sorted(balances, key=lambda b: (usual is None or b.location_id != usual.id, by_id[b.location_id].code))
        for lot_id, qty in parts:
            for b in order:
                take = min(b.quantity, qty) if b.lot_id == lot_id else ZERO
                if take > 0:
                    put(by_id[b.location_id], lot_id, take)
                    qty -= take
    line.locations = [{"code": code, "quantity": str(qty)} for code, qty in moved.items()] or None
    db.flush()  # a linha seguinte tem de ver estes saldos


# ---------------------------------------------------------------------------
# Arrumação e consulta
# ---------------------------------------------------------------------------
def relocate(db: Session, ctx: CompanyContext, moves) -> int:
    """Arruma ou muda de sítio. Não altera o saldo nem o custo do armazém. Ou se fazem todas ou nenhuma."""
    for i, m in enumerate(moves):
        field = f"moves.{i}"
        wh = get_in_company(db, Warehouse, m.warehouse_id, ctx.company.id, "Armazém", f"{field}.warehouse_id")
        item = get_in_company(db, Item, m.item_id, ctx.company.id, "Artigo", f"{field}.item_id")
        if m.from_location_id == m.to_location_id:
            raise AppError("inventory.location_same", "A origem e o destino têm de ser diferentes.", 422, f"{field}.to_location_id")
        lot = None
        if item.tracking != "none":
            lot = db.scalar(select(StockLot).where(StockLot.item_id == item.id, StockLot.code == m.lot)) if m.lot else None
            if lot is None:
                raise AppError("inventory.lots_required", f"{item.code}: indique um lote ou número de série existente.", 422, f"{field}.lot")
        elif m.lot:
            raise AppError("inventory.lots_not_tracked", f"O artigo {item.code} não é gerido por lote.", 422, f"{field}.lot")
        lot_id = lot.id if lot else None
        bal = db.scalar(select(StockBalance).where(StockBalance.warehouse_id == wh.id, StockBalance.item_id == item.id))
        balances = _balances(db, wh.id, item.id)
        if m.from_location_id:
            source = get_in_company(db, StorageLocation, m.from_location_id, ctx.company.id, "Localização", f"{field}.from_location_id")
            _put(db, balances, source, item, lot_id, -m.quantity)
        else:
            stock = bal.quantity if bal else ZERO
            if lot is not None:
                stock = db.scalar(select(LotBalance.quantity).where(
                    LotBalance.warehouse_id == wh.id, LotBalance.lot_id == lot.id)) or ZERO
            loose = stock - sum((b.quantity for b in balances if b.lot_id == lot_id), ZERO)
            if m.quantity > loose:
                raise AppError("inventory.location_insufficient", f"{item.code}: só há {loose} por arrumar.", 409, f"{field}.quantity")
        if m.to_location_id:
            _put(db, balances, _usable(db, ctx, wh.id, m.to_location_id, f"{field}.to_location_id"), item, lot_id, m.quantity)
        if bal is not None:
            bal.updated_at = utcnow()  # muda a versão: uma saída ao mesmo tempo não pode contar com o sítio antigo
        db.flush()
        _log(db, ctx, "relocate", "stock_location", item.id, {
            "warehouse_id": wh.id, "from": m.from_location_id, "to": m.to_location_id, "lot": m.lot, "quantity": m.quantity})
    return len(moves)


def stock_map(db: Session, company_id: str, warehouse_id: str | None = None, item_id: str | None = None,
              location_id: str | None = None) -> list[dict]:
    """Existências por localização, com o que está por arrumar (sem localização) no fim de cada armazém."""
    placed_q = (select(LocationBalance, StorageLocation.code, Item, StockLot.code)
                .join(StorageLocation, StorageLocation.id == LocationBalance.location_id)
                .join(Item, Item.id == LocationBalance.item_id).outerjoin(StockLot, StockLot.id == LocationBalance.lot_id)
                .where(LocationBalance.company_id == company_id, LocationBalance.quantity > 0))
    stock_q = select(StockBalance, Item).join(Item, Item.id == StockBalance.item_id).where(
        StockBalance.company_id == company_id, StockBalance.quantity > 0)
    if warehouse_id:
        placed_q, stock_q = placed_q.where(LocationBalance.warehouse_id == warehouse_id), stock_q.where(StockBalance.warehouse_id == warehouse_id)
    if item_id:
        placed_q, stock_q = placed_q.where(LocationBalance.item_id == item_id), stock_q.where(StockBalance.item_id == item_id)
    if location_id:
        placed_q = placed_q.where(LocationBalance.location_id == location_id)

    def row(b, item, qty, location=None, code=None, lot=None):
        return {"warehouse_id": b.warehouse_id, "location_id": location, "location_code": code, "item_id": item.id,
                "item_code": item.code, "description": item.description, "lot": lot, "quantity": qty}

    out, placed = [], {}
    for b, code, item, lot in db.execute(placed_q):
        out.append(row(b, item, b.quantity, b.location_id, code, lot))
        placed[b.warehouse_id, b.item_id] = placed.get((b.warehouse_id, b.item_id), ZERO) + b.quantity
    if not location_id:
        for b, item in db.execute(stock_q):
            loose = b.quantity - placed.get((b.warehouse_id, b.item_id), ZERO)
            if loose > 0:
                out.append(row(b, item, loose))
    return sorted(out, key=lambda r: (r["warehouse_id"], r["location_code"] is None, r["location_code"] or "", r["item_code"], r["lot"] or ""))
