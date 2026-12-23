"""Stock mínimo e reposição (doc. mestre §8).

Cada artigo pode ter, por armazém, um mínimo e um nível a repor. A posição compara-se com o mínimo assim:
    disponível + a caminho (encomendas a fornecedor, transferências expedidas e requisições pendentes).
Assim, o que já foi pedido não volta a ser proposto.
"""

from collections import defaultdict
from decimal import ROUND_CEILING, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    Item,
    PurchaseOrder,
    PurchaseOrderLine,
    Requisition,
    RequisitionLine,
    StockBalance,
    StockLevel,
    StockTransfer,
    StockTransferLine,
    Warehouse,
)
from app.models.base import utcnow
from app.schemas.purchasing import RequisitionIn, RequisitionLineIn
from app.services import audit, inventory, lots, purchasing

ZERO = Decimal(0)
Key = tuple[str, str]  # (armazém, artigo)


def set_levels(db: Session, ctx: CompanyContext, entries) -> list[StockLevel]:
    """Cria ou actualiza os níveis indicados; os restantes ficam como estão."""
    out, seen = [], set()
    for i, e in enumerate(entries):
        wh = inventory._active_warehouse(db, ctx, e.warehouse_id, f"levels.{i}.warehouse_id")
        if wh.is_transit:
            raise AppError("inventory.warehouse_transit", "Um armazém de trânsito não tem stock mínimo.", 422, f"levels.{i}.warehouse_id")
        item = inventory._stockable_item(db, ctx, e.item_id, f"levels.{i}.item_id")
        if (wh.id, item.id) in seen:
            raise AppError("inventory.level_repeated", f"{item.code}: o artigo está repetido para o mesmo armazém.", 422, f"levels.{i}")
        if e.max_quantity <= e.min_quantity:
            raise AppError("inventory.bad_level", f"{item.code}: o nível a repor tem de ser superior ao mínimo.", 422, f"levels.{i}.max_quantity")
        seen.add((wh.id, item.id))
        level = db.scalar(select(StockLevel).where(StockLevel.warehouse_id == wh.id, StockLevel.item_id == item.id))
        if level is None:
            level = StockLevel(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, warehouse_id=wh.id,
                               item_id=item.id, created_by=ctx.user.id)
            db.add(level)
        level.min_quantity, level.max_quantity, level.updated_by = e.min_quantity, e.max_quantity, ctx.user.id
        db.flush()
        _log(db, ctx, "update", level, {"min": str(e.min_quantity), "max": str(e.max_quantity)})
        out.append(level)
    return out


def delete_level(db: Session, ctx: CompanyContext, level: StockLevel) -> None:
    _log(db, ctx, "delete", level, {"min": str(level.min_quantity), "max": str(level.max_quantity)})
    db.delete(level)


def _log(db: Session, ctx: CompanyContext, action: str, level: StockLevel, changes: dict) -> None:
    audit.record(db, action=action, entity="stock_level", entity_id=level.id, tenant_id=ctx.company.tenant_id,
                 company_id=ctx.company.id, user_id=ctx.user.id,
                 changes={"item_id": level.item_id, "warehouse_id": level.warehouse_id, **changes})


def _sum(rows) -> dict[Key, Decimal]:
    out: dict[Key, Decimal] = defaultdict(lambda: ZERO)
    for warehouse_id, item_id, qty in rows:
        out[warehouse_id, item_id] += qty
    return out


def _incoming(db: Session, company_id: str, item_ids: set[str]) -> tuple[dict, dict, dict]:
    """(encomendado a fornecedores, em trânsito, requisitado) por armazém e artigo."""
    ordered = _sum(
        (wh, item, qty - received) for wh, item, qty, received in db.execute(
            select(PurchaseOrder.warehouse_id, PurchaseOrderLine.item_id, PurchaseOrderLine.quantity, PurchaseOrderLine.qty_received)
            .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderLine.order_id)
            .where(PurchaseOrder.company_id == company_id, PurchaseOrderLine.item_id.in_(item_ids),
                   PurchaseOrder.status.in_(("draft", "approved", "partially_received"))))
        if qty > received)
    transit = _sum(db.execute(
        select(StockTransfer.dest_warehouse_id, StockTransferLine.item_id, StockTransferLine.quantity)
        .join(StockTransfer, StockTransfer.id == StockTransferLine.transfer_id)
        .where(StockTransfer.company_id == company_id, StockTransferLine.item_id.in_(item_ids),
               StockTransfer.status == "in_transit")))
    # ao passar a encomenda a requisição fica `converted` e deixa de contar aqui
    requested = _sum(db.execute(
        select(Requisition.warehouse_id, RequisitionLine.item_id, RequisitionLine.quantity)
        .join(Requisition, Requisition.id == RequisitionLine.requisition_id)
        .where(Requisition.company_id == company_id, RequisitionLine.item_id.in_(item_ids),
               Requisition.warehouse_id.is_not(None), Requisition.status.in_(("draft", "submitted", "approved")))))
    return ordered, transit, requested


def _last_purchases(db: Session, company_id: str, item_ids: set[str]) -> dict[str, tuple]:
    """Último fornecedor e preço líquido em moeda base de cada artigo."""
    out: dict[str, tuple] = {}
    rows = db.execute(
        select(PurchaseOrder, PurchaseOrderLine).join(PurchaseOrderLine, PurchaseOrderLine.order_id == PurchaseOrder.id)
        .where(PurchaseOrder.company_id == company_id, PurchaseOrderLine.item_id.in_(item_ids),
               PurchaseOrder.status.in_(("approved", "partially_received", "received")))
        .order_by(PurchaseOrder.order_date.desc(), PurchaseOrder.created_at.desc()))
    for order, line in rows:
        if line.item_id not in out:
            price = line.unit_price * (1 - line.discount_pct / Decimal(100)) * order.exchange_rate
            out[line.item_id] = (order.supplier_id, order.supplier_name, price.quantize(Decimal("0.0001")))
    return out


def status(db: Session, company_id: str, warehouse_id: str | None = None, *, only_low: bool = True) -> list[dict]:
    """Situação dos artigos com mínimo definido, primeiro os que já não têm stock disponível."""
    query = (select(StockLevel, Item, Warehouse).join(Item, Item.id == StockLevel.item_id)
             .join(Warehouse, Warehouse.id == StockLevel.warehouse_id)
             .where(StockLevel.company_id == company_id, Item.status == "active", Warehouse.status == "active"))
    if warehouse_id:
        query = query.where(StockLevel.warehouse_id == warehouse_id)
    levels = db.execute(query).all()
    if not levels:
        return []
    item_ids = {item.id for _, item, _ in levels}
    balances = {(b.warehouse_id, b.item_id): b for b in db.scalars(select(StockBalance).where(
        StockBalance.company_id == company_id, StockBalance.item_id.in_(item_ids)))}
    unusable = lots.unusable(db, company_id)
    free = {key: inventory.available(b, unusable.get(key, ZERO)) for key, b in balances.items()}
    active = set(db.scalars(select(Warehouse.id).where(
        Warehouse.company_id == company_id, Warehouse.status == "active", Warehouse.is_transit.is_(False))))
    ordered, transit, requested = _incoming(db, company_id, item_ids)
    last = _last_purchases(db, company_id, item_ids)
    out = []
    for level, item, wh in levels:
        key = (wh.id, item.id)
        available = free.get(key, ZERO)
        if only_low and available > level.min_quantity:
            continue
        incoming = [d.get(key, ZERO) for d in (ordered, transit, requested)]
        projected = available + sum(incoming, ZERO)
        suggested = ZERO
        if projected <= level.min_quantity:
            unit = Decimal(1).scaleb(-item.unit.decimals)
            suggested = (level.max_quantity - projected).quantize(unit, rounding=ROUND_CEILING)
        supplier_id, supplier_name, price = last.get(item.id, (None, None, None))
        balance = balances.get(key)
        out.append({
            "warehouse_id": wh.id, "warehouse_code": wh.code, "item_id": item.id, "item_code": item.code,
            "description": item.description, "min_quantity": level.min_quantity, "max_quantity": level.max_quantity,
            "available": available, "ordered": incoming[0], "in_transit": incoming[1], "requested": incoming[2],
            "projected": projected, "suggested_quantity": suggested, "low": available <= level.min_quantity,
            "out_of_stock": available <= 0,
            "available_elsewhere": sum((max(ZERO, q) for (w, i), q in free.items() if i == item.id and w != wh.id and w in active), ZERO),
            "last_supplier_id": supplier_id, "last_supplier_name": supplier_name,
            "estimated_price": price if price is not None else (balance.avg_cost if balance else ZERO),
        })
    return sorted(out, key=lambda r: (not r["out_of_stock"], not r["low"], r["item_code"], r["warehouse_code"]))


def create_requisition(db: Session, ctx: CompanyContext, data) -> Requisition:
    """Requisição (rascunho) com o que falta num armazém. As quantidades são as propostas no momento."""
    wh = inventory._active_warehouse(db, ctx, data.warehouse_id)
    rows = {r["item_id"]: r for r in status(db, ctx.company.id, wh.id) if r["suggested_quantity"] > 0}
    if data.item_ids:
        rows = {k: r for k, r in rows.items() if k in set(data.item_ids)}
    if not rows:
        raise AppError("inventory.nothing_to_replenish", "Não há nada a repor: o stock e o que já está pedido chegam.", 409)
    # muda a versão dos níveis: dois pedidos simultâneos dão conflito em vez de requisitar a dobrar
    for level in db.scalars(select(StockLevel).where(StockLevel.warehouse_id == wh.id, StockLevel.item_id.in_(rows))):
        level.last_requested_at = utcnow()
    return purchasing.create_requisition(db, ctx, RequisitionIn(
        warehouse_id=wh.id, department=data.department, requester=data.requester or ctx.user.full_name,
        priority=data.priority, needed_date=data.needed_date,
        justification=data.justification or f"Reposição do stock mínimo — armazém {wh.code}",
        lines=[RequisitionLineIn(item_id=r["item_id"], quantity=r["suggested_quantity"], estimated_price=r["estimated_price"],
                                 note=(f"Último fornecedor: {r['last_supplier_name']}"[:300] if r["last_supplier_name"] else None))
               for r in rows.values()],
    ))
