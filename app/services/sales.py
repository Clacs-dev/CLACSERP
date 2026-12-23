"""Regras de negócio dos documentos de venda (doc. mestre §4, §11.2, §13.3).

Ciclo: rascunho -> [pendente de aprovação] -> emitido. Só os rascunhos se alteram.
Documentos fiscais emitidos nunca são alterados nem anulados aqui: rectificam-se com NC/ND.
"""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.services.lookup import get_in_company
from app.core.catalog import SALES_DOC_TYPES, SalesDocType
from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    Company,
    CostCenter,
    Customer,
    DocumentSeries,
    Item,
    PriceList,
    Project,
    Salesperson,
    SalesDocument,
    SalesDocumentLine,
    TaxCode,
)
from app.models.base import utcnow
from app.schemas.sales import ConvertIn, SalesDocumentIn, SalesLineIn
from app.services import accounts, archive, audit, events, inventory, lots, saft
from app.services.series import allocate_number, ensure_series

CENT = Decimal("0.01")
ZERO = Decimal(0)
EDITABLE = ("draft",)
CLOSED = ("draft", "pending_approval", "cancelled", "rejected", "expired")
CONVERTIBLE_FROM = {
    "PP": ("issued", "sent", "accepted"),
    "ECL": ("approved", "partially_fulfilled"),
    "GR": ("issued",),
    # A factura pode ser rectificada com NC mesmo já (parcialmente) liquidada (§4.4).
    "FT": ("issued", "partially_liquidated", "liquidated"),
    "FR": ("issued", "partially_liquidated", "liquidated"),
}


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def doc_type_config(doc_type: str) -> SalesDocType:
    cfg = SALES_DOC_TYPES.get(doc_type)
    if cfg is None:
        raise AppError("sales.unknown_doc_type", "Tipo de documento de venda desconhecido.", 422, "doc_type")
    return cfg


def counter_for(source_type: str, target_type: str) -> str | None:
    """Que quantidade da linha de origem é consumida por uma conversão."""
    if source_type == "PP":
        return "qty_converted"
    if target_type == "GR":
        return "qty_delivered"
    if target_type in ("FT", "FR"):
        return "qty_invoiced"
    if target_type == "NC":
        return "qty_credited"
    return None  # ND: sem controlo de quantidades


# ---------------------------------------------------------------------------
# Cálculo
# ---------------------------------------------------------------------------
def compute_line(line: SalesDocumentLine) -> None:
    """Valores por linha arredondados a 2 casas (meio para cima). Imposto e retenção sobre a base líquida de desconto."""
    line.gross_amount = money(line.quantity * line.unit_price)
    line.discount_amount = money(line.gross_amount * line.discount_pct / 100)
    line.base_amount = line.gross_amount - line.discount_amount
    line.tax_amount = money(line.base_amount * line.tax_rate / 100)
    line.retention_amount = money(line.base_amount * (line.retention_rate or ZERO) / 100)
    line.line_total = line.base_amount + line.tax_amount


def compute_totals(doc: SalesDocument) -> None:
    for line in doc.lines:
        compute_line(line)
    doc.gross_total = sum((l.gross_amount for l in doc.lines), ZERO)
    doc.discount_total = sum((l.discount_amount for l in doc.lines), ZERO)
    doc.tax_base = sum((l.base_amount for l in doc.lines), ZERO)
    doc.tax_total = sum((l.tax_amount for l in doc.lines), ZERO)
    doc.total = doc.tax_base + doc.tax_total
    # Retenção na fonte retida pelo cliente; o cliente paga o líquido (§4.2).
    doc.retention_total = sum((l.retention_amount for l in doc.lines), ZERO)
    doc.net_total = doc.total - doc.retention_total


# ---------------------------------------------------------------------------
# Rascunhos
# ---------------------------------------------------------------------------
def _series(db: Session, ctx: CompanyContext, series_id: str, doc_type: str) -> DocumentSeries:
    series = get_in_company(db, DocumentSeries, series_id, ctx.company.id, "Série", "series_id")
    if series.doc_type != doc_type:
        raise AppError("sales.series_type", f"A série não é do tipo {doc_type}.", 422, "series_id")
    if series.status != "open":
        raise AppError("sales.series_closed", "A série está fechada.", 422, "series_id")
    return series


def _series_for(db: Session, ctx: CompanyContext, series_id: str | None, doc_type: str, year: int,
                current_id: str | None = None) -> str:
    """Série indicada; sem ela, a actual do rascunho (se servir para o ano) ou a série por defeito."""
    if series_id:
        return _series(db, ctx, series_id, doc_type).id
    current = db.get(DocumentSeries, current_id) if current_id else None
    if current is not None and current.status == "open" and current.fiscal_year == year:
        return current.id
    return ensure_series(db, ctx.company.id, ctx.company.tenant_id, doc_type, year, user_id=ctx.user.id)


def _active_customer(db: Session, ctx: CompanyContext, customer_id: str) -> Customer:
    customer = get_in_company(db, Customer, customer_id, ctx.company.id, "Cliente", "customer_id")
    if customer.status != "active":
        raise AppError("sales.customer_inactive", "Cliente inactivo ou bloqueado.", 422, "customer_id")
    return customer


def _build_line(
    db: Session, ctx: CompanyContext, doc_type: str, idx: int, data: SalesLineIn,
    price_list: PriceList | None, source_lines: dict[str, SalesDocumentLine],
) -> SalesDocumentLine:
    field = f"lines.{idx}"
    item = get_in_company(db, Item, data.item_id, ctx.company.id, "Artigo", f"{field}.item_id")
    if item.status != "active":
        raise AppError("sales.item_inactive", f"Artigo {item.code} inactivo ou bloqueado.", 422, f"{field}.item_id")
    decimals = item.unit.decimals
    if data.quantity != data.quantity.quantize(Decimal(1).scaleb(-decimals)):
        raise AppError("sales.quantity_decimals", f"A unidade {item.unit.code} admite {decimals} casa(s) decimal(is).", 422, f"{field}.quantity")

    source = None
    if data.source_line_id:
        source = source_lines.get(data.source_line_id)
        if source is None:
            raise AppError("sales.source_line", "A linha de origem não pertence ao documento de origem.", 422, f"{field}.source_line_id")
        if source.item_id != item.id:
            raise AppError("sales.source_line_item", "O artigo difere do da linha de origem.", 422, f"{field}.item_id")

    if doc_type == "NC":
        # Nota de crédito: preço, desconto, imposto e retenção são os do documento rectificado.
        if source is None:
            raise AppError("sales.credit_note_line", "Cada linha da nota de crédito tem de referir a linha da factura.", 422, f"{field}.source_line_id")
        unit_price, discount_pct, tax_code_id = source.unit_price, source.discount_pct, source.tax_code_id
        retention_rate, retention_tax_type = source.retention_rate, source.retention_tax_type
    else:
        price_entry = next((p for p in price_list.prices if p.item_id == item.id), None) if price_list else None
        unit_price = data.unit_price if data.unit_price is not None else (price_entry.price if price_entry else item.sale_price)
        discount_pct = data.discount_pct if data.discount_pct is not None else (price_entry.discount_pct if price_entry else ZERO)
        tax_code_id = data.tax_code_id or item.tax_code_id
        retention_rate = data.retention_rate if data.retention_rate is not None else item.retention_rate
        retention_tax_type = data.retention_tax_type or item.retention_tax_type

    tax = get_in_company(db, TaxCode, tax_code_id, ctx.company.id, "Imposto", f"{field}.tax_code_id")
    if tax.status != "active" and doc_type != "NC":
        raise AppError("sales.tax_inactive", "Imposto inactivo.", 422, f"{field}.tax_code_id")

    if data.lots and doc_type != "GR":
        raise AppError("sales.lots_only_delivery", "Os lotes e números de série indicam-se na guia de remessa.", 422, f"{field}.lots")

    return SalesDocumentLine(
        line_no=idx + 1,
        lots=lots.check(item, data.quantity, data.lots, required=False, field=f"{field}.lots"),
        item_id=item.id,
        item_code=item.code,
        description=data.description or (source.description if source else item.description),
        is_service=item.is_service,
        unit_code=item.unit.code,
        quantity=data.quantity,
        unit_price=unit_price,
        discount_pct=discount_pct,
        tax_code_id=tax.id,
        tax_code=tax.code,
        tax_rate=tax.rate,
        retention_rate=retention_rate or ZERO,
        retention_tax_type=retention_tax_type,
        exemption_code=tax.exemption_code,
        exemption_reason=tax.exemption_reason,
        source_line_id=source.id if source else None,
    )


def save_draft(db: Session, ctx: CompanyContext, data: SalesDocumentIn, doc: SalesDocument | None = None,
               source: SalesDocument | None = None) -> SalesDocument:
    """Cria (doc=None) ou substitui um rascunho. Tudo é validado e recalculado no servidor."""
    doc_type = data.doc_type.upper()
    doc_type_config(doc_type)
    if doc is not None:
        if doc.status not in EDITABLE:
            raise AppError("sales.not_editable", "Só é possível alterar rascunhos.", 409)
        if doc_type != doc.doc_type:
            raise AppError("sales.doc_type_change", "Não é possível mudar o tipo de um documento.", 422, "doc_type")
        source = db.get(SalesDocument, doc.source_document_id) if doc.source_document_id else None

    issue_date = data.issue_date or today()
    series_id = _series_for(db, ctx, data.series_id, doc_type, issue_date.year, doc.series_id if doc else None)
    customer = _active_customer(db, ctx, data.customer_id)
    if source is not None and source.customer_id != customer.id:
        raise AppError("sales.customer_mismatch", "O cliente tem de ser o do documento de origem.", 422, "customer_id")

    base_currency = ctx.company.base_currency
    currency = data.currency or customer.currency or base_currency
    if currency == base_currency:
        exchange_rate = Decimal(1)
    elif data.exchange_rate is None:
        raise AppError("sales.exchange_rate", f"Indique o câmbio {currency}/{base_currency}.", 422, "exchange_rate")
    else:
        exchange_rate = data.exchange_rate

    price_list = None
    if data.price_list_id:
        price_list = get_in_company(db, PriceList, data.price_list_id, ctx.company.id, "Lista de preços", "price_list_id")
        if price_list.currency != currency:
            raise AppError("sales.price_list_currency", "A lista de preços é noutra moeda.", 422, "price_list_id")
    elif customer.price_list_id:
        candidate = db.get(PriceList, customer.price_list_id)
        if candidate and candidate.status == "active" and candidate.currency == currency:
            price_list = candidate

    salesperson_id = data.salesperson_id or customer.salesperson_id
    if data.salesperson_id:
        get_in_company(db, Salesperson, data.salesperson_id, ctx.company.id, "Vendedor", "salesperson_id")

    cost_center = project = None
    if data.cost_center_id:
        cost_center = get_in_company(db, CostCenter, data.cost_center_id, ctx.company.id, "Centro de custo", "cost_center_id")
        if cost_center.status != "active":
            raise AppError("sales.cost_center_inactive", "Centro de custo inactivo.", 422, "cost_center_id")
    if data.project_id:
        project = get_in_company(db, Project, data.project_id, ctx.company.id, "Projecto", "project_id")
        if project.status != "active":
            raise AppError("sales.project_inactive", "Projecto inactivo.", 422, "project_id")

    if data.warehouse_id:
        inventory.sales_warehouse(db, ctx, data.warehouse_id)  # valida (activo, não-trânsito)

    source_lines = {l.id: l for l in source.lines} if source is not None else {}
    lines = [_build_line(db, ctx, doc_type, i, l, price_list, source_lines) for i, l in enumerate(data.lines)]

    values = dict(
        doc_type=doc_type,
        series_id=series_id,
        issue_date=issue_date,
        due_date=data.due_date,
        customer_id=customer.id,
        customer_name=customer.name,
        customer_nif=customer.nif,
        customer_address=", ".join(p for p in (customer.address, customer.city) if p) or None,
        delivery_address=data.delivery_address,
        salesperson_id=salesperson_id,
        price_list_id=price_list.id if price_list else None,
        currency=currency,
        exchange_rate=exchange_rate,
        payment_terms_days=data.payment_terms_days if data.payment_terms_days is not None else customer.payment_terms_days,
        valid_until=data.valid_until,
        cost_center_id=cost_center.id if cost_center else None,
        cost_center_code=cost_center.code if cost_center else None,
        project_id=project.id if project else None,
        project_code=project.code if project else None,
        warehouse_id=data.warehouse_id,
        reason=data.reason,
        notes=data.notes,
    )
    if doc is None:
        doc = SalesDocument(
            **values, tenant_id=ctx.company.tenant_id, company_id=ctx.company.id,
            source_document_id=source.id if source else None, created_by=ctx.user.id,
        )
        db.add(doc)
    else:
        for k, v in values.items():
            setattr(doc, k, v)
        doc.lines = []
        db.flush()
    doc.lines = lines
    doc.updated_by = ctx.user.id
    compute_totals(doc)
    db.flush()
    return doc


# ---------------------------------------------------------------------------
# Emissão e aprovação
# ---------------------------------------------------------------------------
def _validate_for_issue(db: Session, ctx: CompanyContext, doc: SalesDocument) -> SalesDocType:
    cfg = doc_type_config(doc.doc_type)
    if not doc.lines:
        raise AppError("sales.no_lines", "O documento não tem linhas.", 422, "lines")
    if cfg.requires_reason and not (doc.reason and doc.reason.strip()):
        raise AppError("sales.reason_required", "Indique o motivo da rectificação.", 422, "reason")
    if cfg.requires_source and not doc.source_document_id:
        raise AppError("sales.source_required", "A nota de crédito tem de referir uma factura.", 422, "source_document_id")
    if doc.total < 0:
        raise AppError("sales.negative_total", "O total não pode ser negativo.", 422)
    customer = _active_customer(db, ctx, doc.customer_id)
    # Limite de crédito: a encomenda/factura não pode levar o saldo do cliente acima do limite.
    if doc.doc_type in ("ECL", "FT", "FR", "ND") and customer.credit_limit and customer.credit_limit > 0:
        exposure = accounts.credit_exposure(db, ctx, customer, doc.total, doc.currency, doc.exchange_rate)
        if exposure > customer.credit_limit:
            raise AppError("sales.credit_limit",
                           f"Limite de crédito excedido: exposição {exposure} > limite {customer.credit_limit} {customer.currency}.", 409)
    series = _series(db, ctx, doc.series_id, doc.doc_type)
    if doc.issue_date > today():
        raise AppError("sales.future_date", "A data de emissão não pode ser futura.", 422, "issue_date")
    if series.fiscal_year != doc.issue_date.year:
        raise AppError("sales.series_year", f"A série é do exercício {series.fiscal_year}.", 422, "issue_date")
    if cfg.fiscal:
        last = db.scalar(
            select(func.max(SalesDocument.issue_date)).where(
                SalesDocument.series_id == series.id, SalesDocument.number.is_not(None)
            )
        )
        if last and doc.issue_date < last:
            raise AppError("sales.date_order", f"Na série a data não pode ser anterior a {last:%d/%m/%Y}.", 422, "issue_date")
    for line in doc.lines:
        item = db.get(Item, line.item_id)
        if item.status != "active":
            raise AppError("sales.item_inactive", f"Artigo {item.code} inactivo ou bloqueado.", 422)
    return cfg


def needs_approval(ctx: CompanyContext, doc: SalesDocument) -> bool:
    if ctx.has("sales.documents.approve") or doc.doc_type == "NC":
        return False
    limit = ctx.company.max_discount_pct
    return any(line.discount_pct > limit for line in doc.lines)


def _claim(db: Session, doc: SalesDocument, from_status: tuple[str, ...], to_status: str) -> bool:
    """Transição condicional: só uma chamada concorrente ganha (idempotência, §13.3)."""
    result = db.execute(
        update(SalesDocument)
        .where(SalesDocument.id == doc.id, SalesDocument.status.in_(from_status))
        .values(status=to_status)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def _consume_source(db: Session, doc: SalesDocument) -> None:
    if not doc.source_document_id:
        return
    source = db.get(SalesDocument, doc.source_document_id)
    if source.status not in CONVERTIBLE_FROM.get(source.doc_type, ()):
        raise AppError("sales.source_state", f"O documento de origem {source.doc_number} já não pode ser convertido.", 409)
    counter = counter_for(source.doc_type, doc.doc_type)
    if counter is None:
        return
    by_id = {l.id: l for l in source.lines}
    for line in doc.lines:
        src = by_id.get(line.source_line_id) if line.source_line_id else None
        if src is None:
            continue
        _bump(src, counter, line.quantity, source.doc_number)
        # Factura feita a partir de uma guia também conta como facturada na encomenda.
        if counter == "qty_invoiced" and source.doc_type == "GR" and src.source_line_id:
            ecl_line = db.get(SalesDocumentLine, src.source_line_id)
            ecl = db.get(SalesDocument, ecl_line.document_id)
            if ecl.doc_type == "ECL":
                _bump(ecl_line, "qty_invoiced", line.quantity, ecl.doc_number)
                _refresh_source_status(ecl)
    _refresh_source_status(source)


def _bump(src: SalesDocumentLine, counter: str, qty: Decimal, doc_number: str | None) -> None:
    remaining = src.quantity - getattr(src, counter)
    if qty > remaining:
        raise AppError(
            "sales.quantity_exceeded",
            f"{src.item_code}: quantidade {qty} excede o pendente {remaining} em {doc_number}.",
            409,
        )
    setattr(src, counter, getattr(src, counter) + qty)


def _refresh_source_status(source: SalesDocument) -> None:
    if source.doc_type == "PP":
        source.status = "converted"
    elif source.doc_type == "ECL":
        done = [max(l.qty_delivered, l.qty_invoiced) >= l.quantity for l in source.lines]
        progressed = any(l.qty_delivered > 0 or l.qty_invoiced > 0 for l in source.lines)
        source.status = "fulfilled" if all(done) else ("partially_fulfilled" if progressed else source.status)


def _finalize(db: Session, ctx: CompanyContext, doc: SalesDocument, cfg: SalesDocType) -> SalesDocument:
    customer = db.get(Customer, doc.customer_id)
    allocated = allocate_number(db, doc.series_id, ctx.company.id)
    _consume_source(db, doc)
    compute_totals(doc)
    # Dados fiscais do cliente fixados no momento da emissão.
    doc.customer_name = customer.name
    doc.customer_nif = customer.nif
    doc.customer_address = ", ".join(p for p in (customer.address, customer.city) if p) or None
    doc.due_date = doc.due_date or doc.issue_date + timedelta(days=doc.payment_terms_days)
    doc.number = allocated.number
    doc.doc_number = allocated.formatted
    doc.status = cfg.issued_status
    doc.issued_at = utcnow()
    doc.issued_by = ctx.user.id
    # Assinatura fiscal SAF-T (AO): cadeia de Hash por série, fixada agora (facturação / DP 312/2018).
    saft.stamp_signature(db, doc)

    event_type = {
        "ECL": "SalesOrderApproved",
        "GR": "GoodsDispatched",
        "FT": "SalesInvoiceIssued",
        "FR": "SalesInvoiceIssued",
        "ND": "SalesInvoiceIssued",
        "NC": "SalesCreditNoteIssued",
    }.get(doc.doc_type)
    if event_type:
        ev = events.emit(
            db, ctx.company, event_type, "sales_document", doc.id,
            {
                "doc_type": doc.doc_type,
                "doc_number": doc.doc_number,
                "customer_id": doc.customer_id,
                "issue_date": doc.issue_date.isoformat(),
                "due_date": doc.due_date.isoformat() if doc.due_date else None,
                "currency": doc.currency,
                "exchange_rate": str(doc.exchange_rate),
                "total": str(doc.total),
                "tax_base": str(doc.tax_base),
                "tax_total": str(doc.tax_total),
                "retention_total": str(doc.retention_total),
                "net_total": str(doc.net_total),
                "cost_center": doc.cost_center_code,
                "project_id": doc.project_id,
                "source_document_id": doc.source_document_id,
                "lines": [
                    {"line_id": l.id, "item_id": l.item_id, "quantity": str(l.quantity), "is_service": l.is_service}
                    for l in doc.lines
                ],
            },
        )
        # Contas Correntes: a factura/nota gera o documento em aberto do cliente.
        accounts.apply_event(db, ctx, ev)
    # Inventários reage na mesma transacção: a encomenda reserva, a guia dá baixa (e pode bloquear por falta de stock).
    inventory.on_sales_document_issued(db, ctx, doc)
    _stamp_cost(db, ctx, doc)
    # Arquivo digital do documento fiscal emitido, organizado por ano/mês (DP 71/23, art. 26.º).
    if doc.doc_type in ("FT", "FR", "NC", "ND", "GR"):
        archive.archive_sales_document(db, db.get(Company, ctx.company.id), doc)
    log_action(db, ctx, "issue", doc, {"doc_number": doc.doc_number, "total": str(doc.total)})
    return doc


def _stamp_cost(db: Session, ctx: CompanyContext, doc: SalesDocument) -> None:
    """Fixa o custo (CMP) de cada linha para a margem (§4.7).

    - GR: o custo foi gravado pela baixa de stock (motor de valorização).
    - FT/FR/ND/NC: herda o custo da linha de origem (ex.: guia), proporcional à quantidade;
      sem origem com custo, estima pelo custo médio actual do artigo. Serviços não têm custo."""
    if doc.doc_type not in ("FT", "FR", "ND", "NC"):
        return
    for line in doc.lines:
        if line.is_service:
            continue
        src = db.get(SalesDocumentLine, line.source_line_id) if line.source_line_id else None
        if src is not None and src.cost_amount and src.quantity:
            line.cost_amount = money(src.cost_amount * line.quantity / src.quantity)
        else:
            line.cost_amount = money(inventory.avg_cost(db, ctx, line.item_id, doc.warehouse_id) * line.quantity)


def issue(db: Session, ctx: CompanyContext, doc: SalesDocument) -> SalesDocument:
    if doc.status not in ("draft", "pending_approval"):
        return doc  # já emitido: repetir a chamada não duplica nada
    if doc.status == "pending_approval":
        raise AppError("sales.pending_approval", "O documento aguarda aprovação.", 409)
    cfg = _validate_for_issue(db, ctx, doc)
    if needs_approval(ctx, doc):
        if _claim(db, doc, ("draft",), "pending_approval"):
            doc.status = "pending_approval"
            doc.submitted_by = ctx.user.id
            log_action(db, ctx, "submit", doc, {"reason": "desconto acima do limite"})
        return doc
    if not _claim(db, doc, ("draft",), "issuing"):
        db.rollback()
        db.refresh(doc)
        return doc
    return _finalize(db, ctx, doc, cfg)


def approve(db: Session, ctx: CompanyContext, doc: SalesDocument) -> SalesDocument:
    if doc.status != "pending_approval":
        raise AppError("sales.not_pending", "O documento não está pendente de aprovação.", 409)
    if doc.submitted_by == ctx.user.id:
        raise AppError("sales.self_approval", "Quem submete não pode aprovar o próprio documento.", 403)
    cfg = _validate_for_issue(db, ctx, doc)
    if not _claim(db, doc, ("pending_approval",), "issuing"):
        db.rollback()
        db.refresh(doc)
        return doc
    doc.approved_by = ctx.user.id
    doc.approved_at = utcnow()
    return _finalize(db, ctx, doc, cfg)


def reject(db: Session, ctx: CompanyContext, doc: SalesDocument, reason: str) -> SalesDocument:
    if doc.status != "pending_approval":
        raise AppError("sales.not_pending", "O documento não está pendente de aprovação.", 409)
    doc.status = "draft"
    log_action(db, ctx, "reject", doc, None, reason)
    return doc


# ---------------------------------------------------------------------------
# Conversão, decisão de proposta e anulação
# ---------------------------------------------------------------------------
def convert(db: Session, ctx: CompanyContext, source: SalesDocument, data: ConvertIn) -> SalesDocument:
    target = data.target_type.upper()
    cfg = doc_type_config(source.doc_type)
    if target not in cfg.targets:
        raise AppError("sales.invalid_conversion", f"{source.doc_type} não pode ser convertido em {target}.", 422, "target_type")
    if source.status not in CONVERTIBLE_FROM.get(source.doc_type, ()):
        raise AppError("sales.source_state", "O documento de origem não pode ser convertido no estado actual.", 409)
    if source.doc_type == "PP" and _proposal_expired(source):
        raise AppError("sales.proposal_expired", "A proposta expirou (fora do prazo de validade); use expirar.", 409)

    counter = counter_for(source.doc_type, target)
    by_id = {l.id: l for l in source.lines}
    requested = (
        {l.source_line_id: l.quantity for l in data.lines}
        if data.lines is not None
        else {l.id: l.quantity - (getattr(l, counter) if counter else ZERO) for l in source.lines}
    )
    picks_by_line = {l.source_line_id: l.lots for l in data.lines or []}
    lines: list[SalesLineIn] = []
    for line_id, qty in requested.items():
        src = by_id.get(line_id)
        if src is None:
            raise AppError("sales.source_line", "Linha de origem inexistente.", 422, "lines")
        if qty <= 0:
            continue
        lines.append(
            SalesLineIn(
                item_id=src.item_id, quantity=qty, unit_price=src.unit_price, discount_pct=src.discount_pct,
                tax_code_id=src.tax_code_id, retention_rate=src.retention_rate,
                retention_tax_type=src.retention_tax_type, description=src.description,
                source_line_id=src.id, lots=picks_by_line.get(line_id, []),
            )
        )
    if not lines:
        raise AppError("sales.nothing_pending", "Não há quantidades pendentes para converter.", 409)

    doc_in = SalesDocumentIn(
        doc_type=target, series_id=data.series_id, customer_id=source.customer_id, issue_date=data.issue_date,
        currency=source.currency, exchange_rate=source.exchange_rate, price_list_id=source.price_list_id,
        salesperson_id=source.salesperson_id, payment_terms_days=source.payment_terms_days,
        cost_center_id=source.cost_center_id, project_id=source.project_id, warehouse_id=source.warehouse_id,
        delivery_address=source.delivery_address, reason=data.reason, lines=lines,
    )
    doc = save_draft(db, ctx, doc_in, source=source)
    log_action(db, ctx, "convert", doc, {"source": source.doc_number, "target_type": target})
    return doc


def duplicate(db: Session, ctx: CompanyContext, doc: SalesDocument) -> SalesDocument:
    """Cria um novo rascunho a partir de um documento (§4.5): copia dados comerciais e linhas,
    sem número, sem estado e sem ligação de conversão. Documentos que exigem origem (NC) não se duplicam."""
    cfg = doc_type_config(doc.doc_type)
    if cfg.requires_source:
        raise AppError("sales.no_duplicate",
                       f"{doc.doc_type} não se duplica; crie-o a partir do documento de origem.", 422)
    lines = [
        SalesLineIn(
            item_id=l.item_id, quantity=l.quantity, unit_price=l.unit_price, discount_pct=l.discount_pct,
            tax_code_id=l.tax_code_id, retention_rate=l.retention_rate,
            retention_tax_type=l.retention_tax_type, description=l.description,
        )
        for l in doc.lines
    ]
    series = db.get(DocumentSeries, doc.series_id)
    same_series = series is not None and series.status == "open" and series.fiscal_year == today().year
    data = SalesDocumentIn(
        doc_type=doc.doc_type, series_id=doc.series_id if same_series else None, customer_id=doc.customer_id, issue_date=today(),
        currency=doc.currency, exchange_rate=doc.exchange_rate, price_list_id=doc.price_list_id,
        salesperson_id=doc.salesperson_id, payment_terms_days=doc.payment_terms_days,
        cost_center_id=doc.cost_center_id, project_id=doc.project_id, warehouse_id=doc.warehouse_id,
        valid_until=doc.valid_until, delivery_address=doc.delivery_address, reason=doc.reason,
        notes=doc.notes, lines=lines,
    )
    new = save_draft(db, ctx, data)
    log_action(db, ctx, "duplicate", new, {"from": doc.doc_number or doc.id})
    return new


def _proposal_expired(doc: SalesDocument) -> bool:
    return bool(doc.valid_until and doc.valid_until < today())


def send_proposal(db: Session, ctx: CompanyContext, doc: SalesDocument) -> SalesDocument:
    """Marca a proposta emitida como enviada ao cliente (idempotente)."""
    if doc.doc_type != "PP":
        raise AppError("sales.not_proposal", "Só propostas se enviam ao cliente.", 409)
    if doc.status == "sent":
        return doc
    if doc.status != "issued":
        raise AppError("sales.not_issued", "A proposta tem de estar emitida para ser enviada.", 409)
    if _proposal_expired(doc):
        raise AppError("sales.proposal_expired", "A proposta expirou (fora do prazo de validade); use expirar.", 409)
    doc.status = "sent"
    doc.sent_at = utcnow()
    log_action(db, ctx, "send", doc, None)
    return doc


def expire_proposal(db: Session, ctx: CompanyContext, doc: SalesDocument) -> SalesDocument:
    """Marca como expirada uma proposta emitida/enviada cujo prazo de validade passou."""
    if doc.doc_type != "PP" or doc.status not in ("issued", "sent"):
        raise AppError("sales.not_proposal", "Só propostas emitidas ou enviadas podem expirar.", 409)
    if not _proposal_expired(doc):
        raise AppError("sales.not_expired", "A proposta ainda está dentro do prazo de validade.", 409)
    doc.status = "expired"
    log_action(db, ctx, "expire", doc, None)
    return doc


def decide_proposal(db: Session, ctx: CompanyContext, doc: SalesDocument, decision: str, reason: str | None) -> SalesDocument:
    if doc.doc_type != "PP" or doc.status not in ("issued", "sent"):
        raise AppError("sales.not_proposal", "Só propostas emitidas ou enviadas podem ser aceites ou rejeitadas.", 409)
    if _proposal_expired(doc):
        raise AppError("sales.proposal_expired", "A proposta expirou (fora do prazo de validade); use expirar.", 409)
    doc.status = decision
    log_action(db, ctx, decision, doc, None, reason)
    return doc


def cancel(db: Session, ctx: CompanyContext, doc: SalesDocument, reason: str) -> SalesDocument:
    if doc.status in ("draft", "pending_approval"):
        raise AppError("sales.cancel_draft", "Rascunhos eliminam-se; não se anulam.", 409)
    if doc.status == "cancelled":
        return doc
    if doc.doc_type in ("FT", "FR", "NC", "ND"):
        raise AppError("sales.fiscal_cancel", "Documentos fiscais emitidos rectificam-se com nota de crédito ou débito.", 409)
    if any(l.qty_converted > 0 or l.qty_delivered > 0 or l.qty_invoiced > 0 for l in doc.lines):
        raise AppError("sales.has_derived", "Já existem documentos emitidos a partir deste.", 409)
    if doc.doc_type == "GR" and doc.source_document_id:
        # Guia anulada devolve a quantidade à encomenda.
        source = db.get(SalesDocument, doc.source_document_id)
        by_id = {l.id: l for l in source.lines}
        for line in doc.lines:
            if line.source_line_id in by_id:
                src = by_id[line.source_line_id]
                src.qty_delivered -= line.quantity
        progressed = any(l.qty_delivered > 0 or l.qty_invoiced > 0 for l in source.lines)
        source.status = "partially_fulfilled" if progressed else "approved"
    # Inventários: a encomenda liberta reservas; a guia repõe o stock expedido.
    inventory.on_sales_document_cancelled(db, ctx, doc)
    doc.status = "cancelled"
    doc.cancelled_at = utcnow()
    doc.cancelled_by = ctx.user.id
    doc.reason = reason
    log_action(db, ctx, "cancel", doc, None, reason)
    return doc


def delete_draft(db: Session, ctx: CompanyContext, doc: SalesDocument) -> None:
    if doc.status != "draft":
        raise AppError("sales.not_draft", "Só rascunhos podem ser eliminados.", 409)
    log_action(db, ctx, "delete", doc, {"doc_type": doc.doc_type, "total": str(doc.total)})
    db.delete(doc)


def log_action(db: Session, ctx: CompanyContext, action: str, doc: SalesDocument, changes: dict | None, reason: str | None = None):
    audit.record(
        db, action=action, entity="sales_document", entity_id=doc.id, tenant_id=ctx.company.tenant_id,
        company_id=ctx.company.id, user_id=ctx.user.id, changes=changes, reason=reason,
    )
