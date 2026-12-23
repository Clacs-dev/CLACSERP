"""Regras de negócio de Compras (doc. mestre §7, Fase 3).

Ciclo: requisição → encomenda → recepção (entra no stock) → factura do fornecedor (gera evento para
Contas Correntes). Os pedidos de cotação estão em `quotations.py`; falta a avaliação de fornecedores.
"""

from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    Company,
    GoodsReceipt,
    GoodsReceiptLine,
    Item,
    PurchaseInvoice,
    PurchaseInvoiceLine,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReturn,
    PurchaseReturnLine,
    Requisition,
    RequisitionLine,
    Supplier,
    TaxCode,
)
from app.models.base import utcnow
from app.services import accounts, archive, audit, events, exchange, inventory, lots
from app.services.lookup import ensure_unique_code, get_in_company
from app.services.series import allocate_number, ensure_series

CENT = Decimal("0.01")
ZERO = Decimal(0)


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _log(db, ctx, action, entity, entity_id, changes=None, reason=None):
    audit.record(db, action=action, entity=entity, entity_id=entity_id, tenant_id=ctx.company.tenant_id,
                 company_id=ctx.company.id, user_id=ctx.user.id, changes=changes, reason=reason)


def _series(db: Session, ctx: CompanyContext, doc_type: str, year: int) -> str:
    return ensure_series(db, ctx.company.id, ctx.company.tenant_id, doc_type, year)


# ---------------------------------------------------------------------------
# Fornecedores
# ---------------------------------------------------------------------------
def create_supplier(db: Session, ctx: CompanyContext, data) -> Supplier:
    ensure_unique_code(db, Supplier, ctx.company.id, data.code, "fornecedor")
    supplier = Supplier(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id,
                        **data.model_dump())
    db.add(supplier)
    db.flush()
    _log(db, ctx, "create", "supplier", supplier.id, {"code": supplier.code})
    return supplier


def update_supplier(db: Session, ctx: CompanyContext, supplier: Supplier, data) -> Supplier:
    ensure_unique_code(db, Supplier, ctx.company.id, data.code, "fornecedor", exclude_id=supplier.id)
    for field, value in data.model_dump().items():
        setattr(supplier, field, value)
    supplier.updated_by = ctx.user.id
    _log(db, ctx, "update", "supplier", supplier.id, {"code": supplier.code})
    return supplier


def _active_supplier(db: Session, ctx: CompanyContext, supplier_id: str) -> Supplier:
    supplier = get_in_company(db, Supplier, supplier_id, ctx.company.id, "Fornecedor", "supplier_id")
    if supplier.status != "active":
        raise AppError("purchasing.supplier_inactive", f"O fornecedor {supplier.code} não está activo.", 422, "supplier_id")
    return supplier


# ---------------------------------------------------------------------------
# Cálculo de totais
# ---------------------------------------------------------------------------
def _compute_line(line, tax_rate: Decimal) -> None:
    gross = line.quantity * line.unit_price
    base = gross * (Decimal(1) - line.discount_pct / Decimal(100))
    line.tax_rate = tax_rate
    line.base_amount = money(base)
    line.tax_amount = money(base * tax_rate / Decimal(100))


def _compute_totals(doc) -> None:
    gross = sum((l.quantity * l.unit_price for l in doc.lines), ZERO)
    base = sum((l.base_amount for l in doc.lines), ZERO)
    tax = sum((l.tax_amount for l in doc.lines), ZERO)
    doc.gross_total = money(gross)
    doc.tax_base = money(base)
    doc.discount_total = money(gross) - money(base)
    doc.tax_total = money(tax)
    doc.total = money(base) + money(tax)


def _validate_item(db: Session, ctx: CompanyContext, item_id: str, field: str) -> Item:
    item = get_in_company(db, Item, item_id, ctx.company.id, "Artigo", field)
    if item.status != "active":
        raise AppError("purchasing.item_inactive", f"O artigo {item.code} não está activo.", 422, field)
    return item


# ---------------------------------------------------------------------------
# Requisições internas
# ---------------------------------------------------------------------------
def create_requisition(db: Session, ctx: CompanyContext, data) -> Requisition:
    if data.warehouse_id:
        get_in_company(db, inventory.Warehouse, data.warehouse_id, ctx.company.id, "Armazém", "warehouse_id")
    req = Requisition(
        warehouse_id=data.warehouse_id, tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, status="draft",
        department=data.department, requester=data.requester, cost_center=data.cost_center,
        priority=data.priority, justification=data.justification, needed_date=data.needed_date,
        requisition_date=data.requisition_date or today(), created_by=ctx.user.id,
    )
    for i, ln in enumerate(data.lines):
        item = _validate_item(db, ctx, ln.item_id, f"lines.{i}.item_id")
        if ln.quantity <= 0:
            raise AppError("purchasing.bad_quantity", f"{item.code}: quantidade inválida.", 422, f"lines.{i}.quantity")
        req.lines.append(RequisitionLine(
            item_id=item.id, item_code=item.code, description=item.description, quantity=ln.quantity,
            estimated_price=ln.estimated_price or ZERO, note=ln.note,
        ))
    db.add(req)
    db.flush()
    _log(db, ctx, "create", "requisition", req.id, {"department": req.department, "lines": len(req.lines)})
    return req


def _number_requisition(db: Session, ctx: CompanyContext, req: Requisition) -> None:
    if req.doc_number is None:
        allocated = allocate_number(db, _series(db, ctx, "REQ", req.requisition_date.year), ctx.company.id)
        req.number, req.doc_number = allocated.number, allocated.formatted


def submit_requisition(db: Session, ctx: CompanyContext, req: Requisition) -> Requisition:
    if req.status != "draft":
        raise AppError("purchasing.req_state", "Só se submete uma requisição em rascunho.", 409)
    _number_requisition(db, ctx, req)
    req.status = "submitted"
    _log(db, ctx, "submit", "requisition", req.id, {"doc_number": req.doc_number})
    return req


def decide_requisition(db: Session, ctx: CompanyContext, req: Requisition, approve: bool, reason: str | None) -> Requisition:
    if req.status not in ("submitted",):
        raise AppError("purchasing.req_state", "Só se decide uma requisição submetida.", 409)
    _number_requisition(db, ctx, req)  # submetidas antes de haver numeração
    req.status = "approved" if approve else "rejected"
    req.reason = reason
    if approve:
        req.approved_by, req.approved_at = ctx.user.id, utcnow()
    _log(db, ctx, "approve" if approve else "reject", "requisition", req.id, {"status": req.status}, reason)
    return req


# ---------------------------------------------------------------------------
# Encomendas a fornecedor
# ---------------------------------------------------------------------------
def create_order(db: Session, ctx: CompanyContext, data) -> PurchaseOrder:
    supplier = _active_supplier(db, ctx, data.supplier_id)
    warehouse = get_in_company(db, inventory.Warehouse, data.warehouse_id, ctx.company.id, "Armazém", "warehouse_id")
    requisition = None
    if data.requisition_id:
        requisition = get_in_company(db, Requisition, data.requisition_id, ctx.company.id, "Requisição", "requisition_id")
        if requisition.status not in ("approved", "converted"):
            raise AppError("purchasing.req_not_approved", "A requisição tem de estar aprovada.", 422, "requisition_id")
    currency = (data.currency or supplier.currency).upper()
    order = PurchaseOrder(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, status="draft", supplier_id=supplier.id,
        warehouse_id=warehouse.id, requisition_id=requisition.id if requisition else None,
        order_date=data.order_date or today(), expected_date=data.expected_date,
        currency=currency,
        exchange_rate=exchange.document_rate(db, ctx.company, currency, data.exchange_rate, data.order_date),
        payment_terms_days=data.payment_terms_days if data.payment_terms_days is not None else supplier.payment_terms_days,
        created_by=ctx.user.id,
    )
    _fill_order_lines(db, ctx, order, data.lines)
    _compute_totals(order)
    db.add(order)
    db.flush()
    if requisition and requisition.status == "approved":
        requisition.status = "converted"
    _log(db, ctx, "create", "purchase_order", order.id, {"supplier_id": supplier.id, "total": str(order.total)})
    return order


def _fill_order_lines(db: Session, ctx: CompanyContext, order: PurchaseOrder, lines) -> None:
    if not lines:
        raise AppError("purchasing.no_lines", "A encomenda tem de ter pelo menos uma linha.", 422, "lines")
    order.lines.clear()
    for i, ln in enumerate(lines):
        item = _validate_item(db, ctx, ln.item_id, f"lines.{i}.item_id")
        if ln.quantity <= 0:
            raise AppError("purchasing.bad_quantity", f"{item.code}: quantidade inválida.", 422, f"lines.{i}.quantity")
        if ln.unit_price < 0:
            raise AppError("purchasing.bad_price", f"{item.code}: preço inválido.", 422, f"lines.{i}.unit_price")
        tax = get_in_company(db, TaxCode, ln.tax_code_id or item.tax_code_id, ctx.company.id, "Imposto", f"lines.{i}.tax_code_id")
        line = PurchaseOrderLine(
            item_id=item.id, item_code=item.code, description=ln.description or item.description,
            quantity=ln.quantity, unit_price=ln.unit_price, discount_pct=ln.discount_pct or ZERO, tax_code_id=tax.id,
        )
        _compute_line(line, tax.rate)
        order.lines.append(line)


def issue_order(db: Session, ctx: CompanyContext, order: PurchaseOrder) -> PurchaseOrder:
    if order.status != "draft":
        return order  # idempotente para estados já emitidos
    allocated = allocate_number(db, _series(db, ctx, "ECF", order.order_date.year), ctx.company.id)
    supplier = db.get(Supplier, order.supplier_id)
    order.number, order.doc_number = allocated.number, allocated.formatted
    order.supplier_name, order.supplier_nif = supplier.legal_name, supplier.nif
    order.status, order.issued_at, order.issued_by = "approved", utcnow(), ctx.user.id
    events.emit(db, ctx.company, "PurchaseOrderApproved", "purchase_order", order.id,
                {"supplier_id": order.supplier_id, "doc_number": order.doc_number, "total": str(order.total)})
    _log(db, ctx, "issue", "purchase_order", order.id, {"doc_number": order.doc_number, "total": str(order.total)})
    return order


def cancel_order(db: Session, ctx: CompanyContext, order: PurchaseOrder, reason: str | None) -> PurchaseOrder:
    if order.status == "cancelled":
        return order
    if any(l.qty_received > 0 or l.qty_invoiced > 0 for l in order.lines):
        raise AppError("purchasing.order_has_derived", "A encomenda já tem recepções ou facturas.", 409)
    order.status, order.reason = "cancelled", reason
    _log(db, ctx, "cancel", "purchase_order", order.id, None, reason)
    return order


def _order_progress(order: PurchaseOrder) -> None:
    received = [l.qty_received >= l.quantity for l in order.lines]
    if all(received):
        order.status = "received"
    elif any(l.qty_received > 0 for l in order.lines):
        order.status = "partially_received"


# ---------------------------------------------------------------------------
# Recepções de mercadoria
# ---------------------------------------------------------------------------
def create_receipt(db: Session, ctx: CompanyContext, order: PurchaseOrder, data) -> GoodsReceipt:
    if order.status not in ("approved", "partially_received"):
        raise AppError("purchasing.order_not_open", "Só se recebe uma encomenda aprovada ou parcialmente recebida.", 409)
    by_id = {l.id: l for l in order.lines}
    receipt = GoodsReceipt(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, status="draft", order_id=order.id,
        supplier_id=order.supplier_id, warehouse_id=order.warehouse_id, receipt_date=data.receipt_date or today(),
        notes=data.notes, created_by=ctx.user.id,
    )
    # linhas pedidas, ou o que falta receber em toda a encomenda
    picks_by_line = {ln.order_line_id: ln.lots for ln in data.lines}
    requested = {ln.order_line_id: ln.quantity for ln in data.lines} if data.lines else {
        l.id: l.quantity - l.qty_received for l in order.lines if l.quantity - l.qty_received > 0
    }
    for line_id, qty in requested.items():
        src = by_id.get(line_id)
        if src is None:
            raise AppError("purchasing.bad_line", "Linha da encomenda não encontrada.", 422, "lines")
        if qty <= 0:
            continue
        remaining = src.quantity - src.qty_received
        if qty > remaining:
            raise AppError("purchasing.over_receipt",
                           f"{src.item_code}: a receber {qty} excede o pendente {remaining}.", 409)
        item = db.get(Item, src.item_id)
        picks = lots.check(item, qty, picks_by_line.get(line_id), required=True)
        lots.check_new(db, item, picks, refuse_expired=True)
        receipt.lines.append(GoodsReceiptLine(
            order_line_id=src.id, item_id=src.item_id, quantity=qty, lots=picks,
            # o stock valoriza-se em moeda base
            unit_cost=money(src.unit_price * (Decimal(1) - src.discount_pct / Decimal(100)) * order.exchange_rate),
        ))
    if not receipt.lines:
        raise AppError("purchasing.no_lines", "Nada para receber.", 422, "lines")
    db.add(receipt)
    db.flush()
    _log(db, ctx, "create", "goods_receipt", receipt.id, {"order_id": order.id, "lines": len(receipt.lines)})
    return receipt


def confirm_receipt(db: Session, ctx: CompanyContext, receipt: GoodsReceipt) -> GoodsReceipt:
    if receipt.status == "confirmed":
        return receipt
    if receipt.status != "draft":
        raise AppError("purchasing.receipt_state", "Só se confirma uma recepção em rascunho.", 409)
    order = db.get(PurchaseOrder, receipt.order_id)
    by_id = {l.id: l for l in order.lines}
    for ln in receipt.lines:
        src = by_id[ln.order_line_id]
        if ln.quantity > src.quantity - src.qty_received:
            raise AppError("purchasing.over_receipt", f"{src.item_code}: recepção acima do pendente.", 409)
        src.qty_received += ln.quantity
    # entra no stock ao custo da compra (líquido de desconto)
    inventory.stock_in(
        db, ctx, receipt.warehouse_id,
        [(ln.item_id, ln.quantity, ln.unit_cost, ln.lots) for ln in receipt.lines],
        source_type="purchase", source_document_id=receipt.id, source_ref=order.doc_number,
    )
    allocated = allocate_number(db, _series(db, ctx, "VGR", receipt.receipt_date.year), ctx.company.id)
    receipt.number, receipt.doc_number = allocated.number, allocated.formatted
    receipt.status, receipt.confirmed_at, receipt.confirmed_by = "confirmed", utcnow(), ctx.user.id
    _order_progress(order)
    events.emit(db, ctx.company, "GoodsReceiptConfirmed", "goods_receipt", receipt.id,
                {"order_id": order.id, "doc_number": receipt.doc_number, "warehouse_id": receipt.warehouse_id})
    _log(db, ctx, "confirm", "goods_receipt", receipt.id, {"doc_number": receipt.doc_number})
    return receipt


# ---------------------------------------------------------------------------
# Facturas de fornecedor
# ---------------------------------------------------------------------------
def create_invoice(db: Session, ctx: CompanyContext, data) -> PurchaseInvoice:
    supplier = _active_supplier(db, ctx, data.supplier_id)
    order = None
    if data.order_id:
        order = get_in_company(db, PurchaseOrder, data.order_id, ctx.company.id, "Encomenda", "order_id")
        if order.supplier_id != supplier.id:
            raise AppError("purchasing.order_supplier", "A encomenda é de outro fornecedor.", 422, "order_id")
    dup = db.scalar(select(PurchaseInvoice.id).where(
        PurchaseInvoice.company_id == ctx.company.id, PurchaseInvoice.supplier_id == supplier.id,
        PurchaseInvoice.supplier_invoice_number == data.supplier_invoice_number,
    ))
    if dup:
        raise AppError("purchasing.duplicate_invoice",
                       f"Já existe a factura {data.supplier_invoice_number} deste fornecedor.", 409, "supplier_invoice_number")
    invoice_date = data.invoice_date or today()
    currency = (data.currency or supplier.currency).upper()
    invoice = PurchaseInvoice(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, status="draft", supplier_id=supplier.id,
        supplier_invoice_number=data.supplier_invoice_number, order_id=order.id if order else None,
        invoice_date=invoice_date, due_date=data.due_date, currency=currency,
        exchange_rate=exchange.document_rate(db, ctx.company, currency, data.exchange_rate, invoice_date), created_by=ctx.user.id,
    )
    _fill_invoice_lines(db, ctx, invoice, order, data.lines)
    _compute_totals(invoice)
    db.add(invoice)
    db.flush()
    _log(db, ctx, "create", "purchase_invoice", invoice.id, {"supplier_id": supplier.id, "number": data.supplier_invoice_number})
    return invoice


def _fill_invoice_lines(db, ctx, invoice, order, lines) -> None:
    rows = lines
    if not rows and order is not None:  # por defeito, o que falta facturar na encomenda
        rows = [
            _LineProxy(l.item_id, l.quantity - l.qty_invoiced, l.unit_price, l.discount_pct, l.tax_code_id, l.id)
            for l in order.lines if l.quantity - l.qty_invoiced > 0
        ]
    if not rows:
        raise AppError("purchasing.no_lines", "A factura tem de ter pelo menos uma linha.", 422, "lines")
    for i, ln in enumerate(rows):
        item = _validate_item(db, ctx, ln.item_id, f"lines.{i}.item_id")
        if ln.quantity <= 0:
            raise AppError("purchasing.bad_quantity", f"{item.code}: quantidade inválida.", 422, f"lines.{i}.quantity")
        tax = get_in_company(db, TaxCode, ln.tax_code_id or item.tax_code_id, ctx.company.id, "Imposto", f"lines.{i}.tax_code_id")
        source = _invoiced_order_line(order, ln.order_line_id, item, f"lines.{i}.order_line_id") if order else None
        line = PurchaseInvoiceLine(
            order_line_id=source.id if source else None, item_id=item.id, item_code=item.code,
            description=getattr(ln, "description", None) or item.description, quantity=ln.quantity,
            unit_price=ln.unit_price, discount_pct=ln.discount_pct or ZERO, tax_code_id=tax.id,
        )
        _compute_line(line, tax.rate)
        invoice.lines.append(line)
    if order is not None:
        _check_invoice_pending(invoice, order)


def _invoiced_order_line(order: PurchaseOrder, order_line_id: str | None, item: Item, field: str) -> PurchaseOrderLine | None:
    """Linha da encomenda a que a factura se refere: a indicada ou, se só houver uma, a do mesmo artigo.
    Artigos fora da encomenda (p. ex. portes) ficam sem ligação."""
    same_item = [l for l in order.lines if l.item_id == item.id]
    if order_line_id:
        match = next((l for l in same_item if l.id == order_line_id), None)
        if match is None:
            raise AppError("purchasing.bad_line", "Linha da encomenda não encontrada para este artigo.", 422, field)
        return match
    if len(same_item) > 1:
        raise AppError("purchasing.ambiguous_line",
                       f"{item.code} aparece em várias linhas da encomenda: indique order_line_id.", 422, field)
    return same_item[0] if same_item else None


def _check_invoice_pending(invoice: PurchaseInvoice, order: PurchaseOrder) -> None:
    for src in order.lines:
        qty = sum((l.quantity for l in invoice.lines if l.order_line_id == src.id), ZERO)
        pending = src.quantity - src.qty_invoiced
        if qty > pending:
            raise AppError("purchasing.over_invoice",
                           f"{src.item_code}: a facturar {qty} excede o pendente {pending}.", 409, "lines")


class _LineProxy:
    """Linha de factura pré-preenchida a partir da encomenda."""
    def __init__(self, item_id, quantity, unit_price, discount_pct, tax_code_id, order_line_id):
        self.item_id = item_id
        self.quantity = quantity
        self.unit_price = unit_price
        self.discount_pct = discount_pct
        self.tax_code_id = tax_code_id
        self.order_line_id = order_line_id
        self.description = None


def validate_invoice(db: Session, ctx: CompanyContext, invoice: PurchaseInvoice) -> PurchaseInvoice:
    if invoice.status == "validated":
        return invoice
    if invoice.status != "draft":
        raise AppError("purchasing.invoice_state", "Só se valida uma factura em rascunho.", 409)
    # a mesma leitura da encomenda serve para verificar e actualizar: reler abriria uma corrida entre facturas
    order = db.get(PurchaseOrder, invoice.order_id) if invoice.order_id else None
    if order is not None:  # outra factura pode ter sido validada entretanto
        _check_invoice_pending(invoice, order)
    allocated = allocate_number(db, _series(db, ctx, "VFT", invoice.invoice_date.year), ctx.company.id)
    invoice.number, invoice.doc_number = allocated.number, allocated.formatted
    invoice.due_date = invoice.due_date or _add_days(invoice.invoice_date, _supplier_terms(db, invoice.supplier_id))
    invoice.status, invoice.validated_at, invoice.validated_by = "validated", utcnow(), ctx.user.id
    # actualiza o facturado na encomenda
    if order is not None:
        by_id = {l.id: l for l in order.lines}
        for ln in invoice.lines:
            if ln.order_line_id and ln.order_line_id in by_id:
                by_id[ln.order_line_id].qty_invoiced += ln.quantity
    # evento para Contas Correntes: cria a obrigação a pagar ao fornecedor
    ev = events.emit(db, ctx.company, "PurchaseInvoiceValidated", "purchase_invoice", invoice.id, {
        "supplier_id": invoice.supplier_id, "doc_number": invoice.doc_number,
        "supplier_invoice_number": invoice.supplier_invoice_number, "invoice_date": invoice.invoice_date.isoformat(),
        "due_date": invoice.due_date.isoformat() if invoice.due_date else None, "currency": invoice.currency,
        "exchange_rate": str(invoice.exchange_rate),
        "total": str(invoice.total), "tax_base": str(invoice.tax_base), "tax_total": str(invoice.tax_total),
        "order_id": invoice.order_id,
    })
    accounts.apply_event(db, ctx, ev)
    # Arquivo digital do registo da factura de fornecedor (DP 71/23, art. 26.º).
    archive.archive_purchase_invoice(db, db.get(Company, ctx.company.id), invoice, db.get(Supplier, invoice.supplier_id))
    _log(db, ctx, "validate", "purchase_invoice", invoice.id, {"doc_number": invoice.doc_number, "total": str(invoice.total)})
    return invoice


def cancel_receipt(db: Session, ctx: CompanyContext, receipt: GoodsReceipt, reason: str | None) -> GoodsReceipt:
    if receipt.status == "cancelled":
        return receipt
    if receipt.status != "draft":
        raise AppError("purchasing.receipt_state", "Uma recepção confirmada não se anula (já entrou no stock).", 409)
    receipt.status = "cancelled"
    _log(db, ctx, "cancel", "goods_receipt", receipt.id, None, reason)
    return receipt


def cancel_invoice(db: Session, ctx: CompanyContext, invoice: PurchaseInvoice, reason: str | None) -> PurchaseInvoice:
    if invoice.status == "cancelled":
        return invoice
    if invoice.status != "draft":
        raise AppError("purchasing.invoice_state", "Uma factura validada não se anula nesta fase.", 409)
    invoice.status, invoice.reason = "cancelled", reason
    _log(db, ctx, "cancel", "purchase_invoice", invoice.id, None, reason)
    return invoice


def _supplier_terms(db: Session, supplier_id: str) -> int:
    s = db.get(Supplier, supplier_id)
    return s.payment_terms_days if s else 30


def _add_days(d, days: int):
    from datetime import timedelta
    return d + timedelta(days=days)


# ---------------------------------------------------------------------------
# Devoluções a fornecedor (Fase 3b)
# ---------------------------------------------------------------------------
def _return_warehouse(db: Session, ctx: CompanyContext, warehouse_id: str | None):
    if warehouse_id:
        return inventory._active_warehouse(db, ctx, warehouse_id)
    return inventory.default_warehouse(db, ctx.company.id)


def create_return(db: Session, ctx: CompanyContext, data) -> PurchaseReturn:
    supplier = _active_supplier(db, ctx, data.supplier_id)
    warehouse = _return_warehouse(db, ctx, getattr(data, "warehouse_id", None))
    invoice = None
    if data.invoice_id:
        invoice = get_in_company(db, PurchaseInvoice, data.invoice_id, ctx.company.id, "Factura de compra", "invoice_id")
        if invoice.supplier_id != supplier.id:
            raise AppError("purchasing.return_supplier", "A factura é de outro fornecedor.", 422, "invoice_id")
    if not data.lines:
        raise AppError("purchasing.no_lines", "A devolução tem de ter pelo menos uma linha.", 422, "lines")
    ret = PurchaseReturn(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, status="draft", supplier_id=supplier.id,
        warehouse_id=warehouse.id, invoice_id=invoice.id if invoice else None,
        return_date=data.return_date or today(), currency=(data.currency or supplier.currency).upper(),
        reason=data.reason, created_by=ctx.user.id,
    )
    for i, ln in enumerate(data.lines):
        item = _validate_item(db, ctx, ln.item_id, f"lines.{i}.item_id")
        if ln.quantity <= 0:
            raise AppError("purchasing.bad_quantity", f"{item.code}: quantidade inválida.", 422, f"lines.{i}.quantity")
        tax = get_in_company(db, TaxCode, ln.tax_code_id or item.tax_code_id, ctx.company.id, "Imposto", f"lines.{i}.tax_code_id")
        base = money(ln.quantity * ln.unit_price)
        tax_amount = money(base * tax.rate / Decimal(100))
        ret.lines.append(PurchaseReturnLine(
            item_id=item.id, item_code=item.code, description=ln.description or item.description,
            quantity=ln.quantity, unit_price=ln.unit_price, tax_code_id=tax.id, tax_rate=tax.rate,
            base_amount=base, tax_amount=tax_amount, line_total=base + tax_amount,
            lots=lots.check(item, ln.quantity, ln.lots, required=item.tracking == "serial", field=f"lines.{i}.lots"),
        ))
    ret.tax_base = money(sum((l.base_amount for l in ret.lines), ZERO))
    ret.tax_total = money(sum((l.tax_amount for l in ret.lines), ZERO))
    ret.total = ret.tax_base + ret.tax_total
    db.add(ret)
    db.flush()
    _log(db, ctx, "create", "purchase_return", ret.id, {"supplier_id": supplier.id, "lines": len(ret.lines)})
    return ret


def confirm_return(db: Session, ctx: CompanyContext, ret: PurchaseReturn) -> PurchaseReturn:
    if ret.status == "confirmed":
        return ret
    if ret.status != "draft":
        raise AppError("purchasing.return_state", "Só se confirma uma devolução em rascunho.", 409)
    # saída de stock (bloqueia se não houver existências suficientes)
    movement = inventory.stock_out(
        db, ctx, ret.warehouse_id, [(l.item_id, l.quantity, l.lots) for l in ret.lines],
        source_type="purchase_return", source_document_id=ret.id, source_ref=ret.doc_number or "Devolução a fornecedor",
    )
    db.flush()
    ret.stock_movement_id = movement.id
    for line, moved in zip(ret.lines, movement.lines, strict=True):
        line.lots = moved.lots
    # ao câmbio da factura devolvida, para anular exactamente o que ela lançou
    source = db.get(PurchaseInvoice, ret.invoice_id) if ret.invoice_id else None
    rate = exchange.document_rate(db, ctx.company, ret.currency,
                                  source.exchange_rate if source and source.currency == ret.currency else None,
                                  ret.return_date)
    allocated = allocate_number(db, _series(db, ctx, "VDV", ret.return_date.year), ctx.company.id)
    ret.number, ret.doc_number = allocated.number, allocated.formatted
    ret.status, ret.confirmed_at, ret.confirmed_by = "confirmed", utcnow(), ctx.user.id
    # evento para Contas Correntes e Contabilidade: reduz o que se deve ao fornecedor
    ev = events.emit(db, ctx.company, "PurchaseReturnConfirmed", "purchase_return", ret.id, {
        "supplier_id": ret.supplier_id, "doc_number": ret.doc_number, "invoice_id": ret.invoice_id,
        "return_date": ret.return_date.isoformat(), "currency": ret.currency, "exchange_rate": str(rate),
        "total": str(ret.total), "tax_base": str(ret.tax_base), "tax_total": str(ret.tax_total),
    })
    accounts.apply_event(db, ctx, ev)
    _log(db, ctx, "confirm", "purchase_return", ret.id, {"doc_number": ret.doc_number, "total": str(ret.total)})
    return ret


def cancel_return(db: Session, ctx: CompanyContext, ret: PurchaseReturn, reason: str | None) -> PurchaseReturn:
    if ret.status == "cancelled":
        return ret
    if ret.status != "draft":
        raise AppError("purchasing.return_state", "Só se anula uma devolução em rascunho.", 409)
    ret.status = "cancelled"
    _log(db, ctx, "cancel", "purchase_return", ret.id, None, reason)
    return ret
