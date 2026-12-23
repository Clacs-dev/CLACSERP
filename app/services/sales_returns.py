"""Devoluções de cliente (§4.4).

Fluxo: Solicitada → Aprovada → Recebida → Inspeccionada → Creditada (+ Anulada).
- O stock entra na INSPECÇÃO, só nas quantidades aceites (as rejeitadas não voltam ao armazém).
- O crédito gera uma nota de crédito parcial a partir da factura, reaproveitando o pipeline
  fiscal/razão/contas-correntes das vendas. A devolução em si não lança nada no razão.
Anular só é possível antes da inspecção (antes de haver entrada de stock).
"""

from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import CustomerReturn, CustomerReturnLine, Item, SalesDocument, SalesDocumentLine
from app.models.base import utcnow
from app.schemas.sales import ConvertIn, ConvertLineIn, CreditReturnIn, CustomerReturnIn, InspectIn
from app.services import audit, inventory, lots
from app.services import sales as sales_svc
from app.services.lookup import get_in_company
from app.services.series import allocate_number, ensure_series

ZERO = Decimal(0)
CENT = Decimal("0.01")
RETURNABLE_STATES = ("issued", "partially_liquidated", "liquidated")


def _log(db: Session, ctx: CompanyContext, action: str, ret: CustomerReturn, reason: str | None = None) -> None:
    audit.record(db, action=action, entity="customer_return", entity_id=ret.id,
                 tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, user_id=ctx.user.id,
                 changes={"doc_number": ret.doc_number, "status": ret.status}, reason=reason)


def _unit_cost(db: Session, ctx: CompanyContext, src_line, warehouse_id: str | None) -> Decimal:
    """Custo unitário de entrada: o custo da linha da factura, senão o custo médio actual."""
    if src_line.cost_amount and src_line.cost_amount > 0 and src_line.quantity > 0:
        return (src_line.cost_amount / src_line.quantity).quantize(Decimal("0.0001"), ROUND_HALF_UP)
    return inventory.avg_cost(db, ctx, src_line.item_id, warehouse_id)


def _returned_lots(db: Session, line: CustomerReturnLine, src_line, given) -> list | None:
    """Lotes que voltam ao armazém. Compara-os com os da guia de origem, quando a factura veio de uma guia."""
    item = db.get(Item, line.item_id)
    if item.tracking == "none":
        return lots.check(item, line.accepted_quantity, given, required=False)
    origin = src_line
    while origin is not None and not origin.lots:
        origin = db.get(SalesDocumentLine, origin.source_line_id) if origin.source_line_id else None
    delivered = origin.lots if origin is not None else None
    if not given and delivered:
        if lots.total(delivered) == line.accepted_quantity:
            return delivered
        if len(delivered) == 1:
            return [{**delivered[0], "quantity": str(line.accepted_quantity)}]
    picks = lots.check(item, line.accepted_quantity, given, required=True)
    known = {p["code"] for p in delivered or []}
    for p in picks:
        if known and p["code"] not in known:
            raise AppError("sales.return_lot", f"{item.code}: o lote/série {p['code']} não consta da guia de origem.", 422, "lots")
    return picks


def create_return(db: Session, ctx: CompanyContext, data: CustomerReturnIn) -> CustomerReturn:
    src = get_in_company(db, SalesDocument, data.source_document_id, ctx.company.id, "Factura", "source_document_id")
    if src.doc_type not in ("FT", "FR"):
        raise AppError("sales.return_source", "Só facturas (FT/FR) podem ser devolvidas.", 422, "source_document_id")
    if src.status not in RETURNABLE_STATES:
        raise AppError("sales.return_source_state", "A factura tem de estar emitida.", 409)
    if data.warehouse_id:
        inventory.sales_warehouse(db, ctx, data.warehouse_id)  # valida (activo, não-trânsito)

    by_id = {l.id: l for l in src.lines}
    ret = CustomerReturn(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, status="requested",
        source_document_id=src.id, customer_id=src.customer_id, customer_name=src.customer_name,
        warehouse_id=data.warehouse_id, reason=data.reason, notes=data.notes, request_date=today(),
    )
    for i, ln in enumerate(data.lines, start=1):
        src_line = by_id.get(ln.source_line_id)
        if src_line is None:
            raise AppError("sales.return_line", "A linha não pertence à factura de origem.", 422, f"lines.{i-1}.source_line_id")
        remaining = src_line.quantity - src_line.qty_credited
        if ln.quantity > remaining:
            raise AppError("sales.return_exceeds",
                           f"{src_line.item_code}: a devolução excede o disponível ({remaining}).", 422, f"lines.{i-1}.quantity")
        ret.lines.append(CustomerReturnLine(
            line_no=i, source_line_id=src_line.id, item_id=src_line.item_id, item_code=src_line.item_code,
            description=src_line.description, is_service=src_line.is_service, quantity=ln.quantity,
        ))

    series_id = ensure_series(db, ctx.company.id, ctx.company.tenant_id, "DVC", today().year)
    allocated = allocate_number(db, series_id, ctx.company.id)
    ret.series_id, ret.number, ret.doc_number = series_id, allocated.number, allocated.formatted
    db.add(ret)
    db.flush()
    _log(db, ctx, "create", ret)
    return ret


def approve_return(db: Session, ctx: CompanyContext, ret: CustomerReturn) -> CustomerReturn:
    if ret.status != "requested":
        raise AppError("sales.return_state", "Só devoluções solicitadas podem ser aprovadas.", 409)
    ret.status, ret.approved_at = "approved", utcnow()
    _log(db, ctx, "approve", ret)
    return ret


def receive_return(db: Session, ctx: CompanyContext, ret: CustomerReturn) -> CustomerReturn:
    if ret.status != "approved":
        raise AppError("sales.return_state", "Só devoluções aprovadas podem ser recebidas.", 409)
    ret.status, ret.received_at = "received", utcnow()
    _log(db, ctx, "receive", ret)
    return ret


def inspect_return(db: Session, ctx: CompanyContext, ret: CustomerReturn, data: InspectIn) -> CustomerReturn:
    if ret.status != "received":
        raise AppError("sales.return_state", "Só devoluções recebidas podem ser inspeccionadas.", 409)
    accepted_by_line = {l.line_id: l.accepted_quantity for l in data.lines}
    lots_by_line = {l.line_id: l.lots for l in data.lines}
    for line in ret.lines:
        accepted = accepted_by_line.get(line.id, line.quantity)  # omitida: aceita tudo
        if accepted > line.quantity:
            raise AppError("sales.return_accept_exceeds",
                           f"{line.item_code}: aceite ({accepted}) acima do devolvido ({line.quantity}).", 422)
        line.accepted_quantity = accepted

    # Entrada em stock das quantidades aceites (artigos com stock).
    stock_lines, by_src = [], {l.id: l for l in db.get(SalesDocument, ret.source_document_id).lines}
    for line in ret.lines:
        if line.is_service or line.accepted_quantity <= 0:
            continue
        line.unit_cost = _unit_cost(db, ctx, by_src[line.source_line_id], ret.warehouse_id)
        stock_lines.append(SimpleNamespace(item_id=line.item_id, quantity=line.accepted_quantity, unit_cost=line.unit_cost,
                                           lots=_returned_lots(db, line, by_src[line.source_line_id], lots_by_line.get(line.id))))
    if stock_lines:
        wh = inventory.sales_warehouse(db, ctx, ret.warehouse_id)
        mov_in = SimpleNamespace(movement_type="in", warehouse_id=wh.id, movement_date=today(),
                                 reason=f"Devolução {ret.doc_number}", lines=stock_lines)
        mov = inventory.create_movement(db, ctx, mov_in)
        mov.source_type, mov.source_document_id, mov.source_ref = "sales_return", ret.id, ret.doc_number
        inventory.confirm_movement(db, ctx, mov)

    ret.status, ret.inspected_at = "inspected", utcnow()
    _log(db, ctx, "inspect", ret)
    return ret


def credit_return(db: Session, ctx: CompanyContext, ret: CustomerReturn, data: CreditReturnIn) -> SalesDocument:
    if ret.status != "inspected":
        raise AppError("sales.return_state", "Só devoluções inspeccionadas podem ser creditadas.", 409)
    lines = [ConvertLineIn(source_line_id=l.source_line_id, quantity=l.accepted_quantity)
             for l in ret.lines if l.accepted_quantity > 0]
    if not lines:
        raise AppError("sales.return_nothing", "Nenhuma quantidade aceite para creditar.", 409)

    src = db.get(SalesDocument, ret.source_document_id)
    nc = sales_svc.convert(db, ctx, src, ConvertIn(
        target_type="NC", series_id=data.series_id, issue_date=data.issue_date, reason=ret.reason, lines=lines))
    nc = sales_svc.issue(db, ctx, nc)
    ret.status, ret.credited_at, ret.credit_note_id = "credited", utcnow(), nc.id
    _log(db, ctx, "credit", ret)
    return nc


def cancel_return(db: Session, ctx: CompanyContext, ret: CustomerReturn, reason: str | None) -> CustomerReturn:
    if ret.status not in ("requested", "approved", "received"):
        raise AppError("sales.return_state",
                       "Uma devolução inspeccionada ou creditada não se anula (o stock já entrou).", 409)
    ret.status = "cancelled"
    _log(db, ctx, "cancel", ret, reason)
    return ret


def get_return(db: Session, ctx: CompanyContext, return_id: str) -> CustomerReturn:
    return get_in_company(db, CustomerReturn, return_id, ctx.company.id, "Devolução")


def list_returns(db: Session, ctx: CompanyContext, status: str | None, source_document_id: str | None):
    query = select(CustomerReturn).where(CustomerReturn.company_id == ctx.company.id)
    if status:
        query = query.where(CustomerReturn.status == status)
    if source_document_id:
        query = query.where(CustomerReturn.source_document_id == source_document_id)
    return list(db.scalars(query.order_by(CustomerReturn.created_at.desc())))
