"""Regras de negócio de Inventários (doc. mestre §8, Fase 2).

- Valorização por **custo médio ponderado** ou **FIFO**, conforme a empresa: ver `valuation.py`.
- Disponível = físico − reservado. Por defeito não se permite stock negativo (§8.7).
- Integração com Vendas pelos eventos de emissão: a encomenda (ECL) **reserva**; a guia (GR) **dá baixa**
  e liberta a reserva. É chamada dentro da transacção da emissão, por isso a falta de stock bloqueia a guia.
"""

from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    Item,
    PhysicalCount,
    PhysicalCountLine,
    StockBalance,
    StockMovement,
    StockMovementLine,
    StockReservation,
    StockTransfer,
    StockTransferLine,
    Warehouse,
)
from app.models.base import utcnow
from app.services import audit, locations, lots, valuation
from app.services.lookup import ensure_unique_code, get_in_company
from app.services.series import allocate_number, ensure_series

ZERO = Decimal(0)
CENT = Decimal("0.01")
MANUAL_TYPES = {"in": 1, "out": -1, "adjustment_in": 1, "adjustment_out": -1}


def money(value: Decimal) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def avg_cost(db: Session, ctx: CompanyContext, item_id: str, warehouse_id: str | None = None) -> Decimal:
    """Custo médio ponderado actual do artigo (armazém indicado/por omissão, senão qualquer saldo). 0 se não houver."""
    try:
        wh = sales_warehouse(db, ctx, warehouse_id)
    except AppError:
        return ZERO
    bal = db.scalar(select(StockBalance).where(
        StockBalance.company_id == ctx.company.id, StockBalance.warehouse_id == wh.id,
        StockBalance.item_id == item_id))
    if bal is None:
        bal = db.scalar(select(StockBalance).where(
            StockBalance.company_id == ctx.company.id, StockBalance.item_id == item_id,
            StockBalance.quantity > 0))
    return bal.avg_cost if bal is not None else ZERO


# ---------------------------------------------------------------------------
# Auditoria
# ---------------------------------------------------------------------------
def _log(db: Session, ctx: CompanyContext, action: str, entity: str, entity_id: str, changes: dict | None, reason: str | None = None):
    audit.record(
        db, action=action, entity=entity, entity_id=entity_id, tenant_id=ctx.company.tenant_id,
        company_id=ctx.company.id, user_id=ctx.user.id, changes=changes, reason=reason,
    )


# ---------------------------------------------------------------------------
# Armazéns
# ---------------------------------------------------------------------------
def default_warehouse(db: Session, company_id: str) -> Warehouse:
    wh = db.scalar(
        select(Warehouse).where(
            Warehouse.company_id == company_id, Warehouse.status == "active",
            Warehouse.is_default.is_(True), Warehouse.is_transit.is_(False),
        )
    ) or db.scalar(
        select(Warehouse).where(
            Warehouse.company_id == company_id, Warehouse.status == "active", Warehouse.is_transit.is_(False)
        ).order_by(Warehouse.created_at)
    )
    if wh is None:
        raise AppError("inventory.no_warehouse", "A empresa não tem nenhum armazém activo.", 409)
    return wh


def transit_warehouse(db: Session, ctx: CompanyContext) -> Warehouse:
    wh = db.scalar(
        select(Warehouse).where(
            Warehouse.company_id == ctx.company.id, Warehouse.is_transit.is_(True), Warehouse.status == "active"
        ).order_by(Warehouse.created_at)
    )
    if wh is None:  # cria o armazém de trânsito na primeira transferência
        wh = Warehouse(
            tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, code="TRANSITO",
            name="Trânsito", is_transit=True, created_by=ctx.user.id,
        )
        db.add(wh)
        db.flush()
    return wh


# ---------------------------------------------------------------------------
# Saldos e valorização (CMP)
# ---------------------------------------------------------------------------
def _balance(db: Session, ctx: CompanyContext, warehouse_id: str, item_id: str) -> StockBalance:
    bal = db.scalar(
        select(StockBalance).where(
            StockBalance.company_id == ctx.company.id,
            StockBalance.warehouse_id == warehouse_id,
            StockBalance.item_id == item_id,
        )
    )
    if bal is None:
        bal = StockBalance(
            tenant_id=ctx.company.tenant_id, company_id=ctx.company.id,
            warehouse_id=warehouse_id, item_id=item_id, created_by=ctx.user.id,
        )
        db.add(bal)
        db.flush()
    return bal


def available(bal: StockBalance, unusable: Decimal = ZERO) -> Decimal:
    """Físico − reservado − lotes que não se podem vender (`lots.unusable`)."""
    free = bal.quantity - bal.reserved - unusable
    return max(ZERO, free) if unusable else free


def _apply(bal: StockBalance, direction: int, qty: Decimal, unit_cost: Decimal, item_code: str, *,
           returned: bool = False) -> Decimal:
    """Aplica a entrada/saída ao saldo e devolve o custo unitário usado. Bloqueia stock negativo."""
    if direction < 0 and bal.quantity - qty < 0:
        raise AppError(
            "inventory.insufficient_stock",
            f"Stock insuficiente de {item_code}: existem {bal.quantity}, pedido {qty}.",
            409,
        )
    return valuation.apply(bal, direction, qty, unit_cost, returned=returned)


# ---------------------------------------------------------------------------
# Validações de linhas
# ---------------------------------------------------------------------------
def _stockable_item(db: Session, ctx: CompanyContext, item_id: str, field: str) -> Item:
    item = get_in_company(db, Item, item_id, ctx.company.id, "Artigo", field)
    if item.status != "active":
        raise AppError("inventory.item_inactive", f"O artigo {item.code} não está activo.", 422, field)
    if item.item_type == "service":
        raise AppError("inventory.item_not_stockable", f"O artigo {item.code} é um serviço e não tem stock.", 422, field)
    return item


def _active_warehouse(db: Session, ctx: CompanyContext, warehouse_id: str, field: str = "warehouse_id") -> Warehouse:
    wh = get_in_company(db, Warehouse, warehouse_id, ctx.company.id, "Armazém", field)
    if wh.status != "active":
        raise AppError("inventory.warehouse_inactive", f"O armazém {wh.code} não está activo.", 422, field)
    return wh


def sales_warehouse(db: Session, ctx: CompanyContext, warehouse_id: str | None = None) -> Warehouse:
    """Armazém de uma venda: o indicado (activo, não-trânsito) ou o armazém por omissão da empresa."""
    if not warehouse_id:
        return default_warehouse(db, ctx.company.id)
    wh = _active_warehouse(db, ctx, warehouse_id)
    if wh.is_transit:
        raise AppError("inventory.warehouse_transit", "Um armazém de trânsito não pode ser usado em vendas.", 422, "warehouse_id")
    return wh


# ---------------------------------------------------------------------------
# Movimentos manuais
# ---------------------------------------------------------------------------
def check_line(db: Session, ctx: CompanyContext, warehouse_id: str, ln, direction: int, i: int) -> StockMovementLine:
    """Valida uma linha de movimento manual e devolve-a pronta a guardar."""
    item = _stockable_item(db, ctx, ln.item_id, f"lines.{i}.item_id")
    if ln.quantity <= 0:
        raise AppError("inventory.bad_quantity", f"{item.code}: a quantidade tem de ser positiva.", 422, f"lines.{i}.quantity")
    if direction > 0 and (ln.unit_cost is None or ln.unit_cost < 0):
        raise AppError("inventory.cost_required", f"{item.code}: a entrada exige custo unitário.", 422, f"lines.{i}.unit_cost")
    field = f"lines.{i}.lots"
    picks = lots.check(item, ln.quantity, getattr(ln, "lots", None), field=field,
                       required=direction > 0 or item.tracking == "serial")
    if direction > 0:
        lots.check_new(db, item, picks, field=field)
    wh = _active_warehouse(db, ctx, warehouse_id)
    return StockMovementLine(
        item_id=item.id, direction=direction, quantity=ln.quantity, unit_cost=ln.unit_cost or ZERO, lots=picks,
        locations=locations.check(db, wh, item, ln.quantity, picks, getattr(ln, "locations", None), f"lines.{i}.locations"))


def create_movement(db: Session, ctx: CompanyContext, data) -> StockMovement:
    mtype = data.movement_type
    if mtype not in MANUAL_TYPES:
        raise AppError("inventory.bad_movement_type", "Tipo de movimento inválido.", 422, "movement_type")
    wh = _active_warehouse(db, ctx, data.warehouse_id)
    if not data.lines:
        raise AppError("inventory.no_lines", "O movimento tem de ter pelo menos uma linha.", 422, "lines")
    direction = MANUAL_TYPES[mtype]
    mov = StockMovement(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, movement_type=mtype, status="draft",
        warehouse_id=wh.id, movement_date=data.movement_date or today(), reason=data.reason,
        source_type="manual", created_by=ctx.user.id,
    )
    for i, ln in enumerate(data.lines):
        mov.lines.append(check_line(db, ctx, wh.id, ln, direction, i))
    db.add(mov)
    db.flush()
    _log(db, ctx, "create", "stock_movement", mov.id, {"movement_type": mtype, "warehouse_id": wh.id, "lines": len(mov.lines)})
    return mov


def confirm_movement(db: Session, ctx: CompanyContext, mov: StockMovement) -> StockMovement:
    if mov.status == "confirmed":
        return mov  # idempotente
    if mov.status != "draft":
        raise AppError("inventory.not_draft", "Só se confirmam movimentos em rascunho.", 409)
    items = {ln.item_id: _stockable_item(db, ctx, ln.item_id, "lines.item_id") for ln in mov.lines}
    for ln in mov.lines:
        bal = _balance(db, ctx, mov.warehouse_id, ln.item_id)
        ln.unit_cost = _apply(bal, ln.direction, ln.quantity, ln.unit_cost, items[ln.item_id].code)
        lots.move(db, ctx, items[ln.item_id], mov.warehouse_id, ln, ln.lots, sale=mov.movement_type == "out",
                  places=ln.locations)
    allocated = allocate_number(
        db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, "MOV", mov.movement_date.year), ctx.company.id
    )
    mov.number, mov.doc_number = allocated.number, allocated.formatted
    mov.status, mov.confirmed_at, mov.confirmed_by = "confirmed", utcnow(), ctx.user.id
    _log(db, ctx, "confirm", "stock_movement", mov.id, {"doc_number": mov.doc_number})
    return mov


def cancel_movement(db: Session, ctx: CompanyContext, mov: StockMovement, reason: str | None) -> StockMovement:
    if mov.status == "cancelled":
        return mov
    if mov.status != "draft":
        raise AppError(
            "inventory.cannot_cancel",
            "Um movimento confirmado não se anula: corrija com um movimento de sentido contrário.",
            409,
        )
    mov.status = "cancelled"
    _log(db, ctx, "cancel", "stock_movement", mov.id, None, reason)
    return mov


# ---------------------------------------------------------------------------
# Reservas
# ---------------------------------------------------------------------------
def _auto_reserve(db: Session, ctx: CompanyContext, warehouse_id: str, item_id: str, qty: Decimal,
                  source_document_id: str, source_line_id: str | None, source_ref: str | None) -> None:
    """Reserva até ao disponível (best-effort): nunca impede a encomenda — reserva o que houver."""
    bal = _balance(db, ctx, warehouse_id, item_id)
    unusable = lots.unusable(db, ctx.company.id, warehouse_id, item_id).get((warehouse_id, item_id), ZERO)
    take = min(qty, available(bal, unusable))
    if take <= 0:
        return
    bal.reserved = bal.reserved + take
    db.add(StockReservation(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, warehouse_id=warehouse_id, item_id=item_id,
        quantity=take, status="active", source_document_id=source_document_id, source_line_id=source_line_id,
        source_ref=source_ref, created_by=ctx.user.id,
    ))


def _release_for_delivery(db: Session, ctx: CompanyContext, warehouse_id: str, source_ecl_id: str | None,
                          item_id: str, qty: Decimal) -> None:
    """Liberta reservas da encomenda de origem à medida que se expede."""
    if not source_ecl_id:
        return
    remaining = qty
    reservations = db.scalars(
        select(StockReservation).where(
            StockReservation.company_id == ctx.company.id,
            StockReservation.source_document_id == source_ecl_id,
            StockReservation.item_id == item_id,
            StockReservation.status == "active",
        ).order_by(StockReservation.created_at)
    ).all()
    bal = _balance(db, ctx, warehouse_id, item_id)
    for r in reservations:
        if remaining <= 0:
            break
        take = min(r.quantity, remaining)
        r.quantity = r.quantity - take
        bal.reserved = max(ZERO, bal.reserved - take)
        remaining -= take
        if r.quantity <= 0:
            r.status = "satisfied"


# ---------------------------------------------------------------------------
# Transferências entre armazéns (com trânsito)
# ---------------------------------------------------------------------------
def _move(db: Session, ctx: CompanyContext, warehouse_id: str, item: Item, direction: int, qty: Decimal,
          unit_cost: Decimal, picks: list | None, source_ref: str) -> StockMovementLine:
    """Movimento de stock gerado por transferência (sem numeração própria; referencia a transferência)."""
    bal = _balance(db, ctx, warehouse_id, item.id)
    used = _apply(bal, direction, qty, unit_cost, item.code)
    mov = StockMovement(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id,
        movement_type="transfer_in" if direction > 0 else "transfer_out", status="confirmed",
        warehouse_id=warehouse_id, movement_date=today(), source_type="transfer", source_ref=source_ref,
        confirmed_at=utcnow(), confirmed_by=ctx.user.id, created_by=ctx.user.id,
    )
    line = StockMovementLine(item_id=item.id, direction=direction, quantity=qty, unit_cost=used)
    lots.move(db, ctx, item, warehouse_id, line, picks)
    mov.lines.append(line)
    db.add(mov)
    return line


def create_transfer(db: Session, ctx: CompanyContext, data) -> StockTransfer:
    src = _active_warehouse(db, ctx, data.source_warehouse_id, "source_warehouse_id")
    dst = _active_warehouse(db, ctx, data.dest_warehouse_id, "dest_warehouse_id")
    if src.id == dst.id:
        raise AppError("inventory.same_warehouse", "A origem e o destino têm de ser diferentes.", 422, "dest_warehouse_id")
    if not data.lines:
        raise AppError("inventory.no_lines", "A transferência tem de ter pelo menos uma linha.", 422, "lines")
    transfer = StockTransfer(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, source_warehouse_id=src.id, dest_warehouse_id=dst.id,
        status="draft", transfer_date=data.transfer_date or today(), reason=data.reason, created_by=ctx.user.id,
    )
    for i, ln in enumerate(data.lines):
        item = _stockable_item(db, ctx, ln.item_id, f"lines.{i}.item_id")
        if ln.quantity <= 0:
            raise AppError("inventory.bad_quantity", f"{item.code}: a quantidade tem de ser positiva.", 422, f"lines.{i}.quantity")
        picks = lots.check(item, ln.quantity, ln.lots, required=item.tracking == "serial", field=f"lines.{i}.lots")
        transfer.lines.append(StockTransferLine(item_id=item.id, quantity=ln.quantity, lots=picks))
    db.add(transfer)
    db.flush()
    _log(db, ctx, "create", "stock_transfer", transfer.id, {"source": src.id, "dest": dst.id, "lines": len(transfer.lines)})
    return transfer


def dispatch_transfer(db: Session, ctx: CompanyContext, transfer: StockTransfer) -> StockTransfer:
    if transfer.status == "in_transit":
        return transfer
    if transfer.status != "draft":
        raise AppError("inventory.transfer_state", "Só se expede uma transferência em rascunho.", 409)
    transit = transit_warehouse(db, ctx)
    ref = f"TRF {transfer.id[:8]}"
    items = {ln.item_id: _stockable_item(db, ctx, ln.item_id, "lines.item_id") for ln in transfer.lines}
    for ln in transfer.lines:
        item = items[ln.item_id]
        out = _move(db, ctx, transfer.source_warehouse_id, item, -1, ln.quantity, ZERO, ln.lots, ref)
        ln.unit_cost, ln.lots = out.unit_cost, out.lots  # custo e lotes que saem da origem para os levar ao destino
        _move(db, ctx, transit.id, item, 1, ln.quantity, ln.unit_cost, ln.lots, ref)
    allocated = allocate_number(
        db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, "TRF", transfer.transfer_date.year), ctx.company.id
    )
    transfer.number, transfer.doc_number = allocated.number, allocated.formatted
    transfer.status, transfer.dispatched_at = "in_transit", utcnow()
    _log(db, ctx, "dispatch", "stock_transfer", transfer.id, {"doc_number": transfer.doc_number})
    return transfer


def receive_transfer(db: Session, ctx: CompanyContext, transfer: StockTransfer) -> StockTransfer:
    if transfer.status == "received":
        return transfer
    if transfer.status != "in_transit":
        raise AppError("inventory.transfer_state", "Só se recebe uma transferência em trânsito.", 409)
    transit = transit_warehouse(db, ctx)
    ref = transfer.doc_number or f"TRF {transfer.id[:8]}"
    items = {ln.item_id: _stockable_item(db, ctx, ln.item_id, "lines.item_id") for ln in transfer.lines}
    for ln in transfer.lines:
        item = items[ln.item_id]
        _move(db, ctx, transit.id, item, -1, ln.quantity, ln.unit_cost, ln.lots, ref)
        _move(db, ctx, transfer.dest_warehouse_id, item, 1, ln.quantity, ln.unit_cost, ln.lots, ref)
    transfer.status, transfer.received_at = "received", utcnow()
    _log(db, ctx, "receive", "stock_transfer", transfer.id, {"doc_number": transfer.doc_number})
    return transfer


def cancel_transfer(db: Session, ctx: CompanyContext, transfer: StockTransfer, reason: str | None) -> StockTransfer:
    if transfer.status == "cancelled":
        return transfer
    if transfer.status != "draft":
        raise AppError("inventory.transfer_state", "Só se anula uma transferência em rascunho.", 409)
    transfer.status = "cancelled"
    _log(db, ctx, "cancel", "stock_transfer", transfer.id, None, reason)
    return transfer


# ---------------------------------------------------------------------------
# Integração com Vendas (eventos de emissão)
# ---------------------------------------------------------------------------
def on_sales_document_issued(db: Session, ctx: CompanyContext, doc) -> None:
    """Corre dentro da transacção da emissão. ECL reserva; GR dá baixa e liberta a reserva.
    A falta de stock na guia levanta AppError e faz a emissão reverter (sem consumir número)."""
    if doc.doc_type not in ("ECL", "GR"):
        return
    wh = sales_warehouse(db, ctx, getattr(doc, "warehouse_id", None))
    stock_lines = [l for l in doc.lines if not l.is_service and l.quantity and l.quantity > 0]
    if not stock_lines:
        return

    if doc.doc_type == "ECL":
        exists = db.scalar(
            select(StockReservation.id).where(StockReservation.source_document_id == doc.id).limit(1)
        )
        if exists:
            return
        for line in stock_lines:
            item = db.get(Item, line.item_id)
            if item is None or item.item_type == "service":
                continue
            _auto_reserve(db, ctx, wh.id, line.item_id, line.quantity, doc.id, line.id, doc.doc_number)
        return

    # GR: baixa de stock
    already = db.scalar(
        select(StockMovement.id).where(
            StockMovement.source_document_id == doc.id, StockMovement.source_type == "sales"
        ).limit(1)
    )
    if already:
        return
    mov = StockMovement(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, movement_type="out", status="confirmed",
        warehouse_id=wh.id, movement_date=doc.issue_date or today(), source_type="sales",
        source_document_id=doc.id, source_ref=doc.doc_number, confirmed_at=utcnow(), confirmed_by=ctx.user.id,
        created_by=ctx.user.id,
    )
    for line in stock_lines:
        item = db.get(Item, line.item_id)
        if item is None or item.item_type == "service":
            continue
        bal = _balance(db, ctx, wh.id, line.item_id)
        used = _apply(bal, -1, line.quantity, ZERO, item.code)
        out = StockMovementLine(item_id=line.item_id, direction=-1, quantity=line.quantity, unit_cost=used)
        line.lots = lots.move(db, ctx, item, wh.id, out, line.lots, sale=True)
        mov.lines.append(out)
        # Custo da mercadoria vendida (custo médio ou FIFO) fixado na linha de venda, para a margem (§4.7).
        line.cost_amount = money(used * line.quantity)
        _release_for_delivery(db, ctx, wh.id, doc.source_document_id, line.item_id, line.quantity)
    allocated = allocate_number(
        db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, "MOV", mov.movement_date.year), ctx.company.id
    )
    mov.number, mov.doc_number = allocated.number, allocated.formatted
    db.add(mov)


def on_sales_document_cancelled(db: Session, ctx: CompanyContext, doc) -> None:
    """Anular a encomenda liberta as suas reservas; anular a guia repõe o stock que tinha saído."""
    if doc.doc_type == "ECL":
        for r in db.scalars(select(StockReservation).where(
            StockReservation.source_document_id == doc.id, StockReservation.status == "active"
        )):
            bal = _balance(db, ctx, r.warehouse_id, r.item_id)
            bal.reserved = max(ZERO, bal.reserved - r.quantity)
            r.status = "released"
        return

    if doc.doc_type != "GR":
        return
    if db.scalar(select(StockMovement.id).where(
        StockMovement.source_document_id == doc.id, StockMovement.source_type == "sales_cancel"
    ).limit(1)):
        return  # já revertido
    original = db.scalar(select(StockMovement).where(
        StockMovement.source_document_id == doc.id, StockMovement.source_type == "sales", StockMovement.movement_type == "out"
    ))
    if original is None:
        return
    rev = StockMovement(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, movement_type="in", status="confirmed",
        warehouse_id=original.warehouse_id, movement_date=today(), source_type="sales_cancel",
        source_document_id=doc.id, source_ref=f"Anulação {doc.doc_number}", confirmed_at=utcnow(),
        confirmed_by=ctx.user.id, created_by=ctx.user.id,
    )
    for ln in original.lines:
        item = db.get(Item, ln.item_id)
        bal = _balance(db, ctx, original.warehouse_id, ln.item_id)
        _apply(bal, 1, ln.quantity, ln.unit_cost, item.code if item else ln.item_id, returned=True)
        back = StockMovementLine(item_id=ln.item_id, direction=1, quantity=ln.quantity, unit_cost=ln.unit_cost)
        # voltam os mesmos lotes que saíram (o artigo pode entretanto ter deixado de ser rastreado)
        lots.move(db, ctx, item, original.warehouse_id, back, ln.lots if item and item.tracking != "none" else None)
        rev.lines.append(back)
        # a quantidade volta à encomenda de origem: reservar de novo, best-effort
        _auto_reserve(db, ctx, original.warehouse_id, ln.item_id, ln.quantity, doc.source_document_id, None,
                      f"Anulação {doc.doc_number}") if doc.source_document_id else None
    allocated = allocate_number(
        db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, "MOV", rev.movement_date.year), ctx.company.id
    )
    rev.number, rev.doc_number = allocated.number, allocated.formatted
    db.add(rev)


# ---------------------------------------------------------------------------
# Entrada de stock a partir de Compras (recepção de mercadoria)
# ---------------------------------------------------------------------------
def stock_in(db: Session, ctx: CompanyContext, warehouse_id: str, lines: list[tuple[str, Decimal, Decimal, list | None]],
             *, source_type: str, source_document_id: str, source_ref: str | None) -> StockMovement:
    """Dá entrada de stock (entrada confirmada) e actualiza o custo médio. `lines`: (item_id, quantidade, custo, lotes).
    Não aceita lotes já expirados."""
    mov = StockMovement(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, movement_type="in", status="confirmed",
        warehouse_id=warehouse_id, movement_date=today(), source_type=source_type,
        source_document_id=source_document_id, source_ref=source_ref, confirmed_at=utcnow(),
        confirmed_by=ctx.user.id, created_by=ctx.user.id,
    )
    for item_id, qty, cost, picks in lines:
        item = db.get(Item, item_id)
        bal = _balance(db, ctx, warehouse_id, item_id)
        _apply(bal, 1, qty, cost, item.code if item else item_id)
        line = StockMovementLine(item_id=item_id, direction=1, quantity=qty, unit_cost=cost)
        lots.move(db, ctx, item, warehouse_id, line, picks, refuse_expired=True)
        mov.lines.append(line)
    allocated = allocate_number(
        db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, "MOV", mov.movement_date.year), ctx.company.id
    )
    mov.number, mov.doc_number = allocated.number, allocated.formatted
    db.add(mov)
    return mov


def stock_out(db: Session, ctx: CompanyContext, warehouse_id: str, lines: list[tuple[str, Decimal, list | None]],
              *, source_type: str, source_document_id: str, source_ref: str | None) -> StockMovement:
    """Dá saída de stock (saída confirmada ao custo médio). `lines`: (item_id, quantidade, lotes). Bloqueia negativo.
    Devolve o movimento, cujas linhas levam o custo médio e os lotes usados."""
    mov = StockMovement(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, movement_type="out", status="confirmed",
        warehouse_id=warehouse_id, movement_date=today(), source_type=source_type,
        source_document_id=source_document_id, source_ref=source_ref, confirmed_at=utcnow(),
        confirmed_by=ctx.user.id, created_by=ctx.user.id,
    )
    for item_id, qty, picks in lines:
        item = db.get(Item, item_id)
        bal = _balance(db, ctx, warehouse_id, item_id)
        used = _apply(bal, -1, qty, bal.avg_cost, item.code if item else item_id)
        line = StockMovementLine(item_id=item_id, direction=-1, quantity=qty, unit_cost=used)
        lots.move(db, ctx, item, warehouse_id, line, picks)
        mov.lines.append(line)
    allocated = allocate_number(
        db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, "MOV", mov.movement_date.year), ctx.company.id
    )
    mov.number, mov.doc_number = allocated.number, allocated.formatted
    db.add(mov)
    return mov


# ---------------------------------------------------------------------------
# Inventário físico (contagens)
# ---------------------------------------------------------------------------
def create_count(db: Session, ctx: CompanyContext, data) -> PhysicalCount:
    wh = _active_warehouse(db, ctx, data.warehouse_id)
    count = PhysicalCount(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, warehouse_id=wh.id, status="draft",
        count_date=data.count_date or today(), notes=data.notes, created_by=ctx.user.id,
    )
    if data.item_ids:
        item_ids = list(dict.fromkeys(data.item_ids))
    else:  # todos os artigos com saldo neste armazém
        item_ids = list(db.scalars(select(StockBalance.item_id).where(
            StockBalance.company_id == ctx.company.id, StockBalance.warehouse_id == wh.id)))
    if not item_ids:
        raise AppError("inventory.no_items", "Não há artigos para contar neste armazém.", 422, "item_ids")
    for item_id in item_ids:
        item = _stockable_item(db, ctx, item_id, "item_ids")
        bal = db.scalar(select(StockBalance).where(
            StockBalance.company_id == ctx.company.id, StockBalance.warehouse_id == wh.id,
            StockBalance.item_id == item.id))
        count.lines.append(PhysicalCountLine(
            item_id=item.id, system_qty=bal.quantity if bal else ZERO,
            system_lots=lots.snapshot(db, wh.id, item.id) if item.tracking != "none" else None))
    db.add(count)
    db.flush()
    _log(db, ctx, "create", "physical_count", count.id, {"warehouse_id": wh.id, "lines": len(count.lines)})
    return count


def record_counts(db: Session, ctx: CompanyContext, count: PhysicalCount, entries) -> PhysicalCount:
    if count.status != "draft":
        raise AppError("inventory.count_state", "Só se registam contagens enquanto a sessão está aberta.", 409)
    by_item = {l.item_id: l for l in count.lines}
    for e in entries:
        line = by_item.get(e.item_id)
        if line is None:
            raise AppError("inventory.count_item", "Artigo que não faz parte desta contagem.", 422, "item_id")
        if e.counted_qty < 0:
            raise AppError("inventory.bad_quantity", "A quantidade contada não pode ser negativa.", 422, "counted_qty")
        item = db.get(Item, e.item_id)
        picks = lots.check(item, e.counted_qty, e.lots, required=True)
        lots.check_new(db, item, picks)
        line.lots = (picks or []) if item.tracking != "none" else None
        line.counted_qty = e.counted_qty
        line.difference = e.counted_qty - line.system_qty
        line.counted_by = ctx.user.id
    # altera sempre a versão da contagem: uma aprovação em curso não pode usar quantidades antigas
    count.updated_at, count.updated_by = utcnow(), ctx.user.id
    _log(db, ctx, "update", "physical_count", count.id, {"recorded": len(entries)})
    return count


def _count_changes(line: PhysicalCountLine) -> list[tuple[int, Decimal, list | None]]:
    """Acertos de uma linha contada: (sentido, quantidade, lotes). Nos artigos rastreados compara lote a lote,
    porque a quantidade total pode bater certo com os lotes trocados."""
    if line.counted_qty is None:
        return []
    if line.lots is None:
        return [(1 if line.difference > 0 else -1, abs(line.difference), None)] if line.difference else []
    before = {p["code"]: p for p in line.system_lots or []}
    after = {p["code"]: p for p in line.lots}
    ups, downs = [], []
    for code in dict.fromkeys([*after, *before]):
        delta = (Decimal(after[code]["quantity"]) if code in after else ZERO) - (
            Decimal(before[code]["quantity"]) if code in before else ZERO)
        if delta:
            (ups if delta > 0 else downs).append({**(after.get(code) or before[code]), "quantity": str(abs(delta))})
    # primeiro as entradas: numa troca de lotes o saldo total nunca passa por um valor inferior ao real
    return [(sign, lots.total(picks), picks) for sign, picks in ((1, ups), (-1, downs)) if picks]


def approve_count(db: Session, ctx: CompanyContext, count: PhysicalCount) -> PhysicalCount:
    if count.status == "approved":
        return count
    if count.status != "draft":
        raise AppError("inventory.count_state", "Só se aprova uma contagem aberta.", 409)
    diffs = [l for l in count.lines if _count_changes(l)]
    # §12.2: quem registou quantidades com diferença não aprova o acerto (registos antigos: quem abriu a contagem)
    if any((l.counted_by or count.created_by) == ctx.user.id for l in diffs):
        raise AppError("inventory.segregation", "Quem regista a contagem não pode aprovar o acerto.", 409)
    if diffs:
        mov = StockMovement(
            tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, movement_type="adjustment", status="confirmed",
            warehouse_id=count.warehouse_id, movement_date=count.count_date, source_type="count",
            source_document_id=count.id, source_ref="Inventário físico", confirmed_at=utcnow(),
            confirmed_by=ctx.user.id, created_by=ctx.user.id,
        )
        for line in diffs:
            item = db.get(Item, line.item_id)
            bal = _balance(db, ctx, count.warehouse_id, line.item_id)
            for direction, qty, picks in _count_changes(line):
                used = _apply(bal, direction, qty, bal.avg_cost, item.code if item else line.item_id)
                fix = StockMovementLine(item_id=line.item_id, direction=direction, quantity=qty, unit_cost=used)
                lots.move(db, ctx, item, count.warehouse_id, fix, picks)
                mov.lines.append(fix)
        allocated = allocate_number(
            db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, "MOV", count.count_date.year), ctx.company.id)
        mov.number, mov.doc_number = allocated.number, allocated.formatted
        db.add(mov)
        db.flush()
        count.adjustment_movement_id = mov.id
    count.status, count.approved_at, count.approved_by = "approved", utcnow(), ctx.user.id
    _log(db, ctx, "approve", "physical_count", count.id, {"adjusted_lines": len(diffs)})
    return count


def cancel_count(db: Session, ctx: CompanyContext, count: PhysicalCount, reason: str | None) -> PhysicalCount:
    if count.status == "cancelled":
        return count
    if count.status != "draft":
        raise AppError("inventory.count_state", "Só se anula uma contagem aberta.", 409)
    count.status = "cancelled"
    _log(db, ctx, "cancel", "physical_count", count.id, None, reason)
    return count
