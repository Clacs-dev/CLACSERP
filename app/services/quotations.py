"""Pedidos de cotação e comparação de propostas (doc. mestre §7.3, Fase 3b).

Ciclo: pedido (rascunho) → enviado aos fornecedores convidados → propostas registadas → comparação
ponderada → selecção → encomenda. A comparação faz-se na moeda base e sem imposto.

Estados do pedido: draft, sent, responding, received, in_analysis, selected, closed, cancelled.
"""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.config import get_settings
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    PurchaseOrder,
    Quotation,
    QuotationLine,
    QuotationRequest,
    QuotationRequestLine,
    QuotationSupplier,
    Requisition,
    Supplier,
    TaxCode,
)
from app.models.base import utcnow
from app.schemas.purchasing import OrderIn, OrderLineIn
from app.services import email as email_svc
from app.services import exchange, fiscal_print, suppliers
from app.services import purchasing as purchasing_svc
from app.services.lookup import get_in_company
from app.services.purchasing import (
    _active_supplier,
    _compute_line,
    _compute_totals,
    _log,
    _series,
    _validate_item,
    money,
)
from app.services.series import allocate_number

ZERO = Decimal(0)
HUNDRED = Decimal(100)
CRITERIA = ("price", "delivery", "warranty", "quality", "compliance", "history")
OPEN_STATES = ("sent", "responding", "received", "in_analysis")  # aceita propostas e selecção


def _pct(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _require_open(request: QuotationRequest) -> None:
    if request.status not in OPEN_STATES:
        raise AppError("purchasing.rfq_state", "O pedido de cotação não está aberto a propostas.", 409)


# ---------------------------------------------------------------------------
# Pedido de cotação
# ---------------------------------------------------------------------------
def create_request(db: Session, ctx: CompanyContext, data) -> QuotationRequest:
    requisition = None
    if data.requisition_id:
        requisition = get_in_company(db, Requisition, data.requisition_id, ctx.company.id, "Requisição", "requisition_id")
        if requisition.status != "approved":
            raise AppError("purchasing.req_not_approved",
                           "A requisição tem de estar aprovada e ainda não convertida.", 422, "requisition_id")
    request_date = data.request_date or today()
    if data.deadline < request_date:
        raise AppError("purchasing.rfq_deadline", "A data limite é anterior à data do pedido.", 422, "deadline")

    request = QuotationRequest(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, status="draft",
        requisition_id=requisition.id if requisition else None, request_date=request_date, deadline=data.deadline,
        delivery_location=data.delivery_location, terms=data.terms, created_by=ctx.user.id,
        **{f"weight_{c}": getattr(data.weights, c) for c in CRITERIA},
    )
    # linhas pedidas ou, se vazias, as da requisição de origem
    source = data.lines or (requisition.lines if requisition else [])
    if not source:
        raise AppError("purchasing.no_lines", "Indique as linhas ou uma requisição de origem.", 422, "lines")
    for i, ln in enumerate(source):
        item = _validate_item(db, ctx, ln.item_id, f"lines.{i}.item_id")
        request.lines.append(QuotationRequestLine(
            line_no=i + 1, item_id=item.id, item_code=item.code, description=item.description, quantity=ln.quantity,
            specification=ln.specification if data.lines else ln.note,
        ))
    for supplier_id in dict.fromkeys(data.supplier_ids):
        supplier = _active_supplier(db, ctx, supplier_id)
        request.suppliers.append(QuotationSupplier(supplier_id=supplier.id, status="invited"))
    db.add(request)
    db.flush()
    _log(db, ctx, "create", "quotation_request", request.id,
         {"lines": len(request.lines), "suppliers": len(request.suppliers)})
    return request


def send_request(db: Session, ctx: CompanyContext, request: QuotationRequest) -> QuotationRequest:
    """Numera o pedido e abre-o a propostas (idempotente enquanto estiver aberto)."""
    if request.status in OPEN_STATES:
        return request
    if request.status != "draft":
        raise AppError("purchasing.rfq_state", "Só se envia um pedido de cotação em rascunho.", 409)
    if not request.suppliers:
        raise AppError("purchasing.rfq_no_suppliers", "Convide pelo menos um fornecedor.", 422, "supplier_ids")
    allocated = allocate_number(db, _series(db, ctx, "PCT", request.request_date.year), ctx.company.id)
    request.number, request.doc_number = allocated.number, allocated.formatted
    request.status, request.sent_at = "sent", utcnow()
    _log(db, ctx, "send", "quotation_request", request.id, {"doc_number": request.doc_number})
    return request


def invite_supplier(db: Session, ctx: CompanyContext, request: QuotationRequest, supplier_id: str) -> QuotationRequest:
    if request.status not in ("draft", *OPEN_STATES):
        raise AppError("purchasing.rfq_state", "O pedido de cotação já não aceita convites.", 409)
    supplier = _active_supplier(db, ctx, supplier_id)
    if any(s.supplier_id == supplier.id for s in request.suppliers):
        raise AppError("purchasing.rfq_supplier_exists", "O fornecedor já foi convidado.", 409, "supplier_id")
    request.suppliers.append(QuotationSupplier(supplier_id=supplier.id, status="invited"))
    if request.status == "received":
        request.status = "responding"
    db.flush()
    _log(db, ctx, "invite", "quotation_request", request.id, {"supplier_id": supplier.id})
    return request


def email_request(db: Session, ctx: CompanyContext, request: QuotationRequest, supplier_ids: list[str] | None) -> QuotationRequest:
    """Envia o pedido, em PDF, aos convidados. Cada um recebe o seu email, sem ver quem mais foi convidado."""
    _require_open(request)
    if supplier_ids is None:
        targets = [s for s in request.suppliers if s.status == "invited" and s.emailed_at is None]
    else:
        targets = [_invitation(request, sid) for sid in dict.fromkeys(supplier_ids)]
    if not targets:
        raise AppError("purchasing.rfq_nobody_to_email", "Todos os convidados já receberam o pedido ou já responderam.", 409)
    if not get_settings().smtp_configured:
        raise AppError("email.not_configured", "O envio de email não está configurado no servidor.", 409)
    addresses, missing = {}, []
    for target in targets:
        supplier = db.get(Supplier, target.supplier_id)
        addresses[target.id] = suppliers.quotation_emails(db, supplier)
        if not addresses[target.id]:
            missing.append(supplier.code)
    if missing:
        raise AppError("purchasing.rfq_no_email", f"Sem email: {', '.join(missing)}. Registe-o no fornecedor.", 422, "supplier_ids")

    company = ctx.company
    pdf = fiscal_print.build_quotation_request_pdf(company, request)
    body = (f"Exmos. Senhores,\n\nA empresa {company.legal_name} pede a vossa melhor proposta para os artigos do pedido "
            f"{request.doc_number}, em anexo.\n\nData limite para resposta: {request.deadline:%d/%m/%Y}.\n\n"
            f"Com os melhores cumprimentos,\n{company.legal_name}\n")
    filename = f"{request.doc_number.replace(' ', '_').replace('/', '-')}.pdf"
    for target in targets:
        for address in addresses[target.id]:
            email_svc.send_after_commit(db, address, f"Pedido de cotação {request.doc_number} — {company.legal_name}", body,
                                        [(filename, pdf, "application/pdf")], reply_to=company.email)
        target.emailed_to, target.emailed_at = ", ".join(addresses[target.id])[:1000], utcnow()
    _log(db, ctx, "email", "quotation_request", request.id, {"suppliers": [t.supplier_id for t in targets]})
    return request


def _invitation(request: QuotationRequest, supplier_id: str) -> QuotationSupplier:
    invitation = next((s for s in request.suppliers if s.supplier_id == supplier_id), None)
    if invitation is None:
        raise AppError("purchasing.rfq_not_invited", "O fornecedor não foi convidado para este pedido.", 422, "supplier_id")
    return invitation


def _response_progress(request: QuotationRequest) -> None:
    if request.status == "in_analysis":
        return
    pending = any(s.status == "invited" for s in request.suppliers)
    request.status = "responding" if pending else "received"


def decline(db: Session, ctx: CompanyContext, request: QuotationRequest, supplier_id: str, reason: str | None) -> QuotationRequest:
    """O fornecedor informou que não vai apresentar proposta."""
    _require_open(request)
    invitation = _invitation(request, supplier_id)
    if invitation.status == "responded":
        raise AppError("purchasing.rfq_already_responded", "O fornecedor já apresentou proposta.", 409)
    invitation.status = "declined"
    _response_progress(request)
    _log(db, ctx, "decline", "quotation_request", request.id, {"supplier_id": supplier_id}, reason)
    return request


def close_request(db: Session, ctx: CompanyContext, request: QuotationRequest, reason: str | None, cancel: bool) -> QuotationRequest:
    """Encerra sem adjudicar (nenhuma proposta serve) ou anula o pedido."""
    target = "cancelled" if cancel else "closed"
    if request.status == target:
        return request
    allowed = ("draft", *OPEN_STATES, "selected") if cancel else OPEN_STATES
    if request.status not in allowed:
        raise AppError("purchasing.rfq_state", "O estado do pedido de cotação não permite esta operação.", 409)
    request.status, request.reason = target, reason
    _log(db, ctx, "cancel" if cancel else "close", "quotation_request", request.id, None, reason)
    return request


# ---------------------------------------------------------------------------
# Propostas
# ---------------------------------------------------------------------------
def quotations_of(db: Session, request: QuotationRequest) -> list[Quotation]:
    return list(db.scalars(select(Quotation).where(Quotation.request_id == request.id).order_by(Quotation.created_at)))


def _fill_quotation(db: Session, ctx: CompanyContext, request: QuotationRequest, quotation: Quotation,
                    supplier: Supplier, data) -> None:
    received = data.received_date or today()
    if data.valid_until and data.valid_until < received:
        raise AppError("purchasing.quotation_validity", "A validade é anterior à data da proposta.", 422, "valid_until")
    quotation.supplier_reference = data.supplier_reference
    quotation.received_date, quotation.valid_until = received, data.valid_until
    quotation.delivery_days, quotation.warranty_months = data.delivery_days, data.warranty_months
    quotation.payment_terms_days = (
        data.payment_terms_days if data.payment_terms_days is not None else supplier.payment_terms_days)
    quotation.currency = (data.currency or supplier.currency).upper()
    # sem taxa explícita usa a registada: uma taxa errada falsearia a comparação
    quotation.exchange_rate = data.exchange_rate or exchange.get_rate(db, ctx.company, quotation.currency, received)
    if quotation.currency == ctx.company.base_currency and quotation.exchange_rate != 1:
        raise AppError("purchasing.quotation_rate", "A moeda base tem sempre taxa de câmbio 1.", 422, "exchange_rate")
    quotation.notes = data.notes

    by_id = {l.id: l for l in request.lines}
    seen: set[str] = set()
    lines = []
    for i, ln in enumerate(data.lines):
        src = by_id.get(ln.request_line_id)
        if src is None or src.id in seen:
            raise AppError("purchasing.bad_line", "Linha do pedido inexistente ou repetida.", 422, f"lines.{i}.request_line_id")
        seen.add(src.id)
        item = _validate_item(db, ctx, src.item_id, f"lines.{i}.request_line_id")
        tax = get_in_company(db, TaxCode, ln.tax_code_id or item.tax_code_id, ctx.company.id, "Imposto", f"lines.{i}.tax_code_id")
        line = QuotationLine(
            request_line_id=src.id, item_id=item.id, item_code=src.item_code, description=src.description,
            quantity=src.quantity, unit_price=ln.unit_price, discount_pct=ln.discount_pct, tax_code_id=tax.id,
        )
        _compute_line(line, tax.rate)
        lines.append(line)
    if quotation.lines:
        quotation.lines.clear()
        db.flush()  # apaga as linhas antigas antes de inserir as novas (restrição única)
    quotation.lines.extend(lines)
    _compute_totals(quotation)


def create_quotation(db: Session, ctx: CompanyContext, request: QuotationRequest, data) -> Quotation:
    _require_open(request)
    invitation = _invitation(request, data.supplier_id)
    supplier = _active_supplier(db, ctx, data.supplier_id)
    if invitation.status == "responded":
        raise AppError("purchasing.quotation_exists", "O fornecedor já tem proposta; edite a existente.", 409, "supplier_id")
    quotation = Quotation(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, request_id=request.id,
                          supplier_id=supplier.id, status="received", created_by=ctx.user.id,
                          history_score=suppliers.latest_score(db, supplier.id))  # o comprador pode mudá-la
    _fill_quotation(db, ctx, request, quotation, supplier, data)
    db.add(quotation)
    invitation.status = "responded"
    _response_progress(request)
    db.flush()
    _log(db, ctx, "create", "quotation", quotation.id, {"supplier_id": supplier.id, "total": str(quotation.total)})
    return quotation


def update_quotation(db: Session, ctx: CompanyContext, quotation: Quotation, data) -> Quotation:
    request = db.get(QuotationRequest, quotation.request_id)
    _require_open(request)
    supplier = _active_supplier(db, ctx, quotation.supplier_id)
    before = str(quotation.total)
    _fill_quotation(db, ctx, request, quotation, supplier, data)
    quotation.updated_by = ctx.user.id
    db.flush()
    _log(db, ctx, "update", "quotation", quotation.id, {"total": [before, str(quotation.total)]})
    return quotation


def score_quotation(db: Session, ctx: CompanyContext, quotation: Quotation, data) -> Quotation:
    """Pontua qualidade, conformidade e histórico; o pedido passa a 'em análise'."""
    request = db.get(QuotationRequest, quotation.request_id)
    _require_open(request)
    changes = data.model_dump(exclude_unset=True)
    for field, value in changes.items():
        setattr(quotation, field, value)
    request.status = "in_analysis"
    _log(db, ctx, "score", "quotation", quotation.id, {k: None if v is None else str(v) for k, v in changes.items()})
    return quotation


# ---------------------------------------------------------------------------
# Comparação ponderada
# ---------------------------------------------------------------------------
def _net_base(quotation: Quotation) -> Decimal:
    return money(quotation.tax_base * quotation.exchange_rate)


def compare(db: Session, request: QuotationRequest) -> dict:
    """Pontua (0-100) e ordena as propostas elegíveis.

    Preço e prazo: melhor/valor. Garantia: valor/melhor. Os restantes critérios são pontuados pelo
    comprador; por pontuar contam 0 e vêm em `missing_scores`. Propostas incompletas ou caducadas
    aparecem sem pontuação e não podem ser seleccionadas.
    """
    rows, by_id = [], {}
    decided = request.selected_at is not None  # depois da selecção, a validade já não muda o resultado
    for q in quotations_of(db, request):
        by_id[q.id] = q
        supplier = db.get(Supplier, q.supplier_id)
        problems = []
        if len(q.lines) < len(request.lines):
            problems.append("incomplete")
        if not decided and q.valid_until and q.valid_until < today():
            problems.append("expired")
        if not decided and supplier.status != "active":
            problems.append("supplier_inactive")
        rows.append({
            "quotation_id": q.id, "supplier_id": q.supplier_id, "supplier_name": supplier.legal_name,
            "status": q.status, "currency": q.currency, "total": q.total, "net_total_base": _net_base(q),
            "delivery_days": q.delivery_days, "warranty_months": q.warranty_months,
            "payment_terms_days": q.payment_terms_days, "valid_until": q.valid_until,
            "late": q.received_date > request.deadline, "eligible": not problems, "problems": problems,
            "missing_scores": [c for c in ("quality", "compliance", "history")
                               if getattr(q, f"{c}_score") is None and getattr(request, f"weight_{c}") > 0],
            "scores": None, "weighted_score": None, "rank": None,
        })

    eligible = [r for r in rows if r["eligible"]]
    average = None
    if eligible:
        average = money(sum((r["net_total_base"] for r in eligible), ZERO) / len(eligible))
        best_price = min(r["net_total_base"] for r in eligible)
        best_days = min(r["delivery_days"] for r in eligible)
        best_warranty = max(r["warranty_months"] for r in eligible)
        for r in eligible:
            q = by_id[r["quotation_id"]]
            scores = {
                "price": HUNDRED if r["net_total_base"] == best_price else best_price / r["net_total_base"] * HUNDRED,
                # +1 dia para que a entrega imediata (0 dias) não anule todas as outras
                "delivery": Decimal(best_days + 1) / Decimal(r["delivery_days"] + 1) * HUNDRED,
                "warranty": Decimal(r["warranty_months"]) / best_warranty * HUNDRED if best_warranty else ZERO,
                "quality": q.quality_score or ZERO,
                "compliance": q.compliance_score or ZERO,
                "history": q.history_score or ZERO,
            }
            r["scores"] = {c: _pct(s) for c, s in scores.items()}
            r["weighted_score"] = _pct(sum((scores[c] * getattr(request, f"weight_{c}") / HUNDRED for c in CRITERIA), ZERO))
        eligible.sort(key=lambda r: (-r["weighted_score"], r["net_total_base"], r["supplier_name"]))
        for rank, r in enumerate(eligible, 1):
            r["rank"] = rank

    # poupança da proposta escolhida ou, antes da selecção, da recomendada
    chosen = next((r for r in eligible if r["status"] == "selected"), eligible[0] if eligible else None)
    return {
        "request_id": request.id, "doc_number": request.doc_number, "status": request.status,
        "weights": {c: getattr(request, f"weight_{c}") for c in CRITERIA},
        "average_net_base": average,
        "saving_vs_average": average - chosen["net_total_base"] if chosen else None,
        "recommended_quotation_id": eligible[0]["quotation_id"] if eligible else None,
        "quotations": eligible + [r for r in rows if not r["eligible"]],
    }


def select_quotation(db: Session, ctx: CompanyContext, quotation: Quotation, reason: str | None) -> Quotation:
    """Escolhe a proposta vencedora. Se não for a recomendada, exige justificação."""
    request = db.get(QuotationRequest, quotation.request_id)
    if quotation.status == "selected" and request.status == "selected":
        return quotation
    _require_open(request)
    row = next(r for r in compare(db, request)["quotations"] if r["quotation_id"] == quotation.id)
    if not row["eligible"]:
        raise AppError("purchasing.quotation_not_eligible",
                       "A proposta está incompleta ou caducada, ou o fornecedor está inactivo.", 409)
    if row["rank"] != 1 and not (reason or "").strip():
        raise AppError("purchasing.selection_reason",
                       "Esta proposta não é a mais bem pontuada: justifique a escolha.", 422, "reason")
    for other in quotations_of(db, request):
        other.status = "selected" if other.id == quotation.id else "rejected"
    request.status, request.selection_reason = "selected", reason
    request.selected_at, request.selected_by = utcnow(), ctx.user.id
    _log(db, ctx, "select", "quotation", quotation.id,
         {"request_id": request.id, "rank": row["rank"], "score": str(row["weighted_score"])}, reason)
    return quotation


def create_order(db: Session, ctx: CompanyContext, request: QuotationRequest, data) -> PurchaseOrder:
    """Cria a encomenda (rascunho) com os preços e condições da proposta seleccionada e encerra o pedido."""
    quotation = db.scalar(select(Quotation).where(Quotation.request_id == request.id, Quotation.status == "selected"))
    if quotation is None or request.status not in ("selected", "closed"):
        raise AppError("purchasing.rfq_not_selected", "Seleccione primeiro uma proposta.", 409)
    existing = db.scalar(select(PurchaseOrder.id).where(
        PurchaseOrder.quotation_id == quotation.id, PurchaseOrder.status != "cancelled"))
    if existing:
        raise AppError("purchasing.rfq_ordered", "Esta proposta já deu origem a uma encomenda.", 409)
    order_date = data.order_date or today()
    order = purchasing_svc.create_order(db, ctx, OrderIn(
        supplier_id=quotation.supplier_id, warehouse_id=data.warehouse_id, requisition_id=request.requisition_id,
        order_date=order_date, expected_date=order_date + timedelta(days=quotation.delivery_days),
        currency=quotation.currency, exchange_rate=quotation.exchange_rate,
        payment_terms_days=quotation.payment_terms_days,
        lines=[OrderLineIn(item_id=l.item_id, description=l.description, quantity=l.quantity, unit_price=l.unit_price,
                           discount_pct=l.discount_pct, tax_code_id=l.tax_code_id) for l in quotation.lines],
    ))
    order.quotation_id = quotation.id
    request.status = "closed"
    _log(db, ctx, "order", "quotation_request", request.id, {"order_id": order.id, "quotation_id": quotation.id})
    return order
