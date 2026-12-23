"""Regras de negócio de Contas Correntes (doc. mestre §5, Fase 4).

Os documentos em aberto nascem dos eventos de facturação (outbox): vendas geram contas a receber,
compras geram contas a pagar. Recebimentos e pagamentos alocam-se a esses documentos; o remanescente
fica como adiantamento (por aplicar). Uma liquidação confirmada só se corrige por estorno.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    CollectionReminder,
    Company,
    Customer,
    DomainEvent,
    OpenItem,
    SalesDocument,
    Settlement,
    SettlementAllocation,
    Supplier,
)
from app.models.base import utcnow
from app.models import TreasuryAccount
from app.services import archive, audit, events, exchange, treasury
from app.services.lookup import get_in_company
from app.services.series import allocate_number, ensure_series

CENT = Decimal("0.01")
ZERO = Decimal(0)
CC_EVENTS = {"SalesInvoiceIssued", "SalesCreditNoteIssued", "PurchaseInvoiceValidated", "PurchaseReturnConfirmed"}


def money(value: Decimal) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _log(db, ctx, action, entity, entity_id, changes=None, reason=None):
    audit.record(db, action=action, entity=entity, entity_id=entity_id, tenant_id=ctx.company.tenant_id,
                 company_id=ctx.company.id, user_id=ctx.user.id, changes=changes, reason=reason)


def _as_date(value) -> date | None:
    return date.fromisoformat(value[:10]) if value else None


# Documentos de venda a receber cujo estado acompanha a liquidação (§4.4).
_LIQUIDATABLE = ("FT", "FR", "ND")
_LIQUIDATION_STATES = ("issued", "partially_liquidated", "liquidated")


def _reflect_sales_status(db: Session, item: OpenItem) -> None:
    """A factura (a receber) reflecte a liquidação: emitida → parcialmente liquidada → liquidada."""
    if item.kind != "receivable" or item.source_doc_type not in _LIQUIDATABLE:
        return
    doc = db.get(SalesDocument, item.source_doc_id)
    if doc is None or doc.status not in _LIQUIDATION_STATES:
        return
    if item.original_amount > 0 and item.settled_amount >= item.original_amount:
        doc.status = "liquidated"
    elif item.settled_amount > 0:
        doc.status = "partially_liquidated"
    else:
        doc.status = "issued"


# ---------------------------------------------------------------------------
# Consumo de eventos de facturação (outbox) → documentos em aberto
# ---------------------------------------------------------------------------
def apply_event(db: Session, ctx: CompanyContext, event: DomainEvent) -> bool:
    """Cria o documento em aberto a partir de um evento de facturação. Idempotente (marca o evento)."""
    if event.event_type not in CC_EVENTS or event.processed_at is not None:
        return False
    p = event.payload or {}
    if event.event_type in ("PurchaseInvoiceValidated", "PurchaseReturnConfirmed"):
        kind, party_type, party_id = "payable", "supplier", p.get("supplier_id")
        party = db.get(Supplier, party_id)
        party_name = party.legal_name if party else None
        # A devolução a fornecedor reduz o que lhe devemos: documento em aberto com sinal negativo.
        if event.event_type == "PurchaseReturnConfirmed":
            doc_type, issue = "VDV", _as_date(p.get("return_date"))
            amount = money(Decimal(p.get("total", "0")) * Decimal(-1))
        else:
            doc_type, issue = "VFT", _as_date(p.get("invoice_date"))
            amount = money(Decimal(p.get("total", "0")))
    else:
        kind, party_type, party_id = "receivable", "customer", p.get("customer_id")
        party = db.get(Customer, party_id)
        party_name = party.name if party else None
        doc_type, issue = p.get("doc_type"), _as_date(p.get("issue_date"))
        sign = Decimal(-1) if event.event_type == "SalesCreditNoteIssued" else Decimal(1)
        # O cliente retém a retenção na fonte e paga o líquido: é esse o valor em aberto a receber.
        amount = money(Decimal(p.get("net_total", p.get("total", "0"))) * sign)

    exists = db.scalar(select(OpenItem.id).where(
        OpenItem.company_id == ctx.company.id, OpenItem.source_doc_id == event.aggregate_id))
    if not exists and party_id:
        db.add(OpenItem(
            tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, kind=kind, party_type=party_type,
            party_id=party_id, party_name=party_name, source_doc_type=doc_type, source_doc_id=event.aggregate_id,
            source_doc_number=p.get("doc_number"), issue_date=issue or today(), due_date=_as_date(p.get("due_date")),
            currency=p.get("currency", ctx.company.base_currency), original_amount=amount,
            exchange_rate=Decimal(p["exchange_rate"]) if p.get("exchange_rate") else None,
            status="settled" if amount == 0 else "open", created_by=ctx.user.id,
        ))
    event.processed_at = utcnow()
    event.attempts = (event.attempts or 0) + 1
    return True


def process_pending(db: Session, ctx: CompanyContext) -> int:
    """Processa os eventos de facturação ainda por consumir (ex.: emitidos antes deste módulo existir)."""
    pending = db.scalars(
        select(DomainEvent).where(
            DomainEvent.company_id == ctx.company.id, DomainEvent.processed_at.is_(None),
            DomainEvent.event_type.in_(CC_EVENTS),
        ).order_by(DomainEvent.created_at)
    ).all()
    return sum(1 for ev in pending if apply_event(db, ctx, ev))


# ---------------------------------------------------------------------------
# Recebimentos e pagamentos (liquidações)
# ---------------------------------------------------------------------------
def balance_in_base(db: Session, company, item: OpenItem) -> Decimal:
    """Saldo do documento em moeda base, ao câmbio com que foi emitido."""
    rate = exchange.document_rate(db, company, item.currency, item.exchange_rate, item.issue_date)
    return money((item.original_amount - item.settled_amount) * rate)


def credit_exposure(db: Session, ctx: CompanyContext, customer: Customer, amount: Decimal, currency: str,
                    rate: Decimal) -> Decimal:
    """Saldo a receber mais `amount`, na moeda do cliente (a do limite de crédito).

    Bloqueia o cliente até ao fim da transacção: duas facturas simultâneas são avaliadas uma após a outra.
    """
    db.execute(update(Customer).where(Customer.id == customer.id).values(updated_at=Customer.updated_at)
               .execution_options(synchronize_session=False))
    rows = db.scalars(select(OpenItem).where(
        OpenItem.company_id == ctx.company.id, OpenItem.kind == "receivable", OpenItem.party_id == customer.id)
        .execution_options(populate_existing=True)).all()
    same = amount if currency == customer.currency else ZERO
    in_base = ZERO if currency == customer.currency else money(amount * rate)
    for item in rows:
        if item.currency == customer.currency:
            same += item.original_amount - item.settled_amount
        else:
            in_base += balance_in_base(db, ctx.company, item)
    if in_base:
        same += money(in_base / exchange.get_rate(db, ctx.company, customer.currency))
    return same


def _party(db: Session, ctx: CompanyContext, kind: str, party_id: str):
    if kind == "receipt":
        party = get_in_company(db, Customer, party_id, ctx.company.id, "Cliente", "party_id")
        return "customer", party.name, party.status
    party = get_in_company(db, Supplier, party_id, ctx.company.id, "Fornecedor", "party_id")
    return "supplier", party.legal_name, party.status


def _check_currency(settlement: Settlement, item: OpenItem) -> None:
    """As alocações não são convertidas: documento e liquidação têm de estar na mesma moeda."""
    if item.currency.upper() != settlement.currency.upper():
        raise AppError("accounts.currency_mismatch",
                       f"O documento {item.source_doc_number} é em {item.currency} e a liquidação em "
                       f"{settlement.currency}.", 422, "allocations")


def create_settlement(db: Session, ctx: CompanyContext, kind: str, data) -> Settlement:
    if data.amount is None or data.amount <= 0:
        raise AppError("accounts.bad_amount", "O valor tem de ser superior a zero.", 422, "amount")
    party_type, party_name, status = _party(db, ctx, kind, data.party_id)
    if status != "active":
        raise AppError("accounts.party_inactive", "O parceiro não está activo.", 422, "party_id")
    # Pagamento a fornecedor acima do limite da empresa fica pendente de aprovação (§12.2).
    limit = ctx.company.payment_approval_limit or ZERO
    need_approval = kind == "payment" and limit > 0 and money(data.amount) > limit
    currency = (data.currency or ctx.company.base_currency).upper()
    on = data.settlement_date or today()
    settlement = Settlement(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, kind=kind, party_type=party_type,
        party_id=data.party_id, party_name=party_name, settlement_date=on,
        method=data.method, reference=data.reference, currency=currency,
        exchange_rate=exchange.document_rate(db, ctx.company, currency, data.exchange_rate, on),
        amount=money(data.amount), allocated_amount=ZERO,
        status="pending_approval" if need_approval else "confirmed",
        treasury_account_id=getattr(data, "account_id", None), submitted_by=ctx.user.id,
        notes=data.notes, created_by=ctx.user.id,
    )
    if settlement.treasury_account_id:  # já aqui, para um pagamento pendente não falhar só na aprovação
        treasury.settlement_account(db, ctx, settlement.treasury_account_id, settlement.currency)
    db.add(settlement)
    db.flush()
    # Valida sempre as alocações; só as aplica aos documentos se não ficar pendente de aprovação.
    _apply(db, ctx, settlement, data.allocations or [], apply=not need_approval)
    if need_approval:
        _log(db, ctx, "submit", "settlement", settlement.id, {"amount": str(settlement.amount)})
        return settlement
    _finalize_settlement(db, ctx, settlement)
    _log(db, ctx, "create", "settlement", settlement.id,
         {"kind": kind, "amount": str(settlement.amount), "doc_number": settlement.doc_number})
    return settlement


def _currency_payload(settlement: Settlement) -> dict:
    rate = settlement.exchange_rate
    return {"currency": settlement.currency, "exchange_rate": str(rate) if rate is not None else None}


def _finalize_settlement(db: Session, ctx: CompanyContext, settlement: Settlement) -> None:
    """Numera a liquidação, move o dinheiro (se houver conta) e emite o evento para a Contabilidade."""
    allocated = allocate_number(
        db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, "RC" if settlement.kind == "receipt" else "PG",
                          settlement.settlement_date.year), ctx.company.id)
    settlement.number, settlement.doc_number = allocated.number, allocated.formatted
    account_type = None
    if settlement.treasury_account_id:
        treasury.post_settlement(db, ctx, settlement.treasury_account_id, settlement.kind, settlement.amount,
                                 settlement.currency, settlement.party_name, settlement.id, settlement.reference or settlement.doc_number)
        acc = db.get(TreasuryAccount, settlement.treasury_account_id)
        account_type = acc.account_type if acc else None
    events.emit(db, ctx.company, "CustomerReceiptConfirmed" if settlement.kind == "receipt" else "SupplierPaymentExecuted",
                "settlement", settlement.id, {
                    "party_id": settlement.party_id, "party_type": settlement.party_type,
                    "amount": str(settlement.amount), "date": settlement.settlement_date.isoformat(),
                    "account_type": account_type, "doc_number": settlement.doc_number, **_currency_payload(settlement)})
    # Arquivo digital do recibo/pagamento e, nos recebimentos, envio do recibo ao cliente (DP 71/23).
    company = db.get(Company, ctx.company.id)
    if settlement.kind == "receipt":
        customer = db.get(Customer, settlement.party_id)
        arch = archive.archive_settlement(db, company, settlement, party_nif=customer.nif if customer else None)
        if customer and customer.email:
            archive.email_receipt(db, customer.email, company, arch, archive.get_pdf(arch))
    else:
        supplier = db.get(Supplier, settlement.party_id)
        archive.archive_settlement(db, company, settlement, party_nif=supplier.nif if supplier else None)


def approve_payment(db: Session, ctx: CompanyContext, settlement: Settlement) -> Settlement:
    """Aprova e executa um pagamento pendente. Quem submeteu não pode ser quem aprova (§12.2)."""
    if settlement.status == "confirmed":
        return settlement
    if settlement.status != "pending_approval":
        raise AppError("accounts.settlement_state", "Esta liquidação não está pendente de aprovação.", 409)
    if settlement.submitted_by and settlement.submitted_by == ctx.user.id:
        raise AppError("accounts.segregation", "Quem regista o pagamento não o pode aprovar.", 409)
    # Aplica agora as alocações registadas (revalidando o saldo em aberto).
    total = ZERO
    want_kind = "payable"
    for alloc in settlement.allocations:
        item = db.get(OpenItem, alloc.open_item_id)
        if item is None or item.kind != want_kind:
            raise AppError("accounts.wrong_kind", "Documento incompatível.", 422)
        _check_currency(settlement, item)
        balance = item.original_amount - item.settled_amount
        if alloc.amount > balance:
            raise AppError("accounts.over_allocation",
                           f"Alocação {alloc.amount} excede o saldo {balance} do documento {item.source_doc_number}.", 409)
        item.settled_amount += alloc.amount
        item.status = "settled" if item.settled_amount >= item.original_amount else "partially_settled"
        alloc.allocated_at = utcnow()
        total += alloc.amount
    settlement.allocated_amount = total
    _finalize_settlement(db, ctx, settlement)
    settlement.status, settlement.approved_by, settlement.approved_at = "confirmed", ctx.user.id, utcnow()
    _log(db, ctx, "approve", "settlement", settlement.id, {"doc_number": settlement.doc_number})
    return settlement


def reject_payment(db: Session, ctx: CompanyContext, settlement: Settlement, reason: str) -> Settlement:
    """Recusa um pagamento pendente. Nada foi pago nem liquidado; as alocações ficam como histórico.

    Quem o registou também o pode retirar: a segregação só se aplica a aprovar.
    """
    if settlement.status == "rejected":
        return settlement
    if settlement.status != "pending_approval":
        raise AppError("accounts.settlement_state", "Só se rejeita um pagamento pendente de aprovação.", 409)
    settlement.status, settlement.rejection_reason = "rejected", reason
    _log(db, ctx, "reject", "settlement", settlement.id, {"amount": str(settlement.amount)}, reason)
    return settlement


def allocate(db: Session, ctx: CompanyContext, settlement: Settlement, allocations) -> Settlement:
    if settlement.status != "confirmed":
        raise AppError("accounts.settlement_state", "A liquidação não aceita novas alocações.", 409)
    _apply(db, ctx, settlement, allocations)
    _log(db, ctx, "allocate", "settlement", settlement.id, {"allocated": str(settlement.allocated_amount)})
    return settlement


def reverse_settlement(db: Session, ctx: CompanyContext, settlement: Settlement, reason: str,
                       on: date | None = None) -> Settlement:
    """Estorna um recebimento ou pagamento: reabre os documentos, devolve o dinheiro à conta e avisa a Contabilidade.

    A liquidação e as suas alocações ficam guardadas como histórico; só deixam de contar.
    """
    if settlement.status == "reversed":
        return settlement
    if settlement.status != "confirmed":
        raise AppError("accounts.settlement_state", "Só se estorna uma liquidação confirmada.", 409)
    on = treasury.reversal_day(settlement.settlement_date, on)
    items: dict[str, OpenItem] = {}
    for alloc in settlement.allocations:
        item = items.get(alloc.open_item_id) or db.get(OpenItem, alloc.open_item_id)
        items[item.id] = item
        item.settled_amount = item.settled_amount - alloc.amount
        item.status = "partially_settled" if item.settled_amount > 0 else "open"
        _reflect_sales_status(db, item)
    treasury.reverse_settlement_posting(db, ctx, settlement.id, reason, on)
    settlement.allocated_amount = ZERO
    settlement.status, settlement.reversed_at, settlement.reversed_by = "reversed", utcnow(), ctx.user.id
    settlement.reversal_date, settlement.reversal_reason = on, reason
    account = db.get(TreasuryAccount, settlement.treasury_account_id) if settlement.treasury_account_id else None
    events.emit(db, ctx.company, "CustomerReceiptReversed" if settlement.kind == "receipt" else "SupplierPaymentReversed",
                "settlement", settlement.id, {
                    "party_id": settlement.party_id, "party_type": settlement.party_type,
                    "amount": str(settlement.amount), "date": on.isoformat(),
                    "account_type": account.account_type if account else None, "doc_number": settlement.doc_number,
                    **_currency_payload(settlement)})  # o mesmo câmbio do original: o estorno anula-o por inteiro
    _log(db, ctx, "reverse", "settlement", settlement.id, {"doc_number": settlement.doc_number, "documents": len(items)}, reason)
    return settlement


def _apply(db: Session, ctx: CompanyContext, settlement: Settlement, allocations, apply: bool = True) -> None:
    """Valida as alocações. Se apply=False (pagamento pendente de aprovação), regista-as sem
    tocar nos documentos em aberto nem no valor alocado — isso só acontece na aprovação."""
    want_kind = "receivable" if settlement.kind == "receipt" else "payable"
    remaining = settlement.amount - settlement.allocated_amount
    total = ZERO
    for a in allocations:
        if a.amount <= 0:
            raise AppError("accounts.bad_amount", "O valor da alocação tem de ser positivo.", 422, "allocations")
        item = get_in_company(db, OpenItem, a.open_item_id, ctx.company.id, "Documento em aberto", "allocations")
        if item.kind != want_kind:
            raise AppError("accounts.wrong_kind", "O documento não é compatível com esta liquidação.", 422, "allocations")
        if item.party_id != settlement.party_id:
            raise AppError("accounts.wrong_party", "O documento é de outro parceiro.", 422, "allocations")
        _check_currency(settlement, item)
        balance = item.original_amount - item.settled_amount
        if a.amount > balance:
            raise AppError("accounts.over_allocation",
                           f"Alocação {a.amount} excede o saldo em aberto {balance} do documento {item.source_doc_number}.",
                           409, "allocations")
        if apply:
            item.settled_amount = item.settled_amount + a.amount
            item.status = "settled" if item.settled_amount >= item.original_amount else "partially_settled"
            _reflect_sales_status(db, item)
        settlement.allocations.append(
            SettlementAllocation(open_item_id=item.id, amount=a.amount, allocated_at=utcnow() if apply else None))
        total += a.amount
    if total > remaining:
        raise AppError("accounts.over_amount",
                       "A soma das alocações excede o valor disponível da liquidação.", 409, "allocations")
    if apply:
        settlement.allocated_amount = settlement.allocated_amount + total


# ---------------------------------------------------------------------------
# Cobranças: antiguidade de saldos (aging) e lembretes
# ---------------------------------------------------------------------------
def _bucket(days: int) -> str:
    if days <= 0:
        return "not_due"
    if days <= 30:
        return "d_1_30"
    if days <= 60:
        return "d_31_60"
    if days <= 90:
        return "d_61_90"
    return "d_90_plus"


_BUCKETS = ("not_due", "d_1_30", "d_31_60", "d_61_90", "d_90_plus")


def _level_for(days: int) -> int:
    if days <= 30:
        return 1
    if days <= 60:
        return 2
    return 3


def _aging_rows(db: Session, ctx: CompanyContext, as_of: date, kind: str, in_base: bool = False):
    """Agrega, por parceiro, o saldo em aberto por escalão de atraso em relação a `as_of`.

    Com `in_base=True`, cada saldo é convertido para a moeda base da empresa pela taxa da data do
    documento (mapa consolidado multimoeda); exige taxa registada para cada moeda estrangeira."""
    rows = db.scalars(select(OpenItem).where(
        OpenItem.company_id == ctx.company.id, OpenItem.kind == kind)).all()
    by_party: dict[str, dict] = {}
    base = ctx.company.base_currency.upper()
    for i in rows:
        bal = i.original_amount - i.settled_amount
        if bal == 0:
            continue
        if in_base and i.currency and i.currency.upper() != base:
            bal = exchange.convert_to_base(db, ctx.company, bal, i.currency, i.issue_date)
        days = (as_of - i.due_date).days if i.due_date else 0
        bucket = _bucket(days)
        p = by_party.setdefault(i.party_id, {
            "party_id": i.party_id, "party_name": i.party_name,
            "currency": base if in_base else None,
            "buckets": {b: ZERO for b in _BUCKETS}, "total": ZERO,
            "overdue": ZERO, "oldest_due": None, "max_days": 0, "overdue_count": 0,
        })
        p["buckets"][bucket] += bal
        p["total"] += bal
        if bucket != "not_due" and bal > 0:
            p["overdue"] += bal
            p["overdue_count"] += 1
            p["max_days"] = max(p["max_days"], days)
            if p["oldest_due"] is None or (i.due_date and i.due_date < p["oldest_due"]):
                p["oldest_due"] = i.due_date
    return sorted(by_party.values(), key=lambda r: r["overdue"], reverse=True)


def aging(db: Session, ctx: CompanyContext, as_of: date | None = None, kind: str = "receivable",
          in_base: bool = False):
    return _aging_rows(db, ctx, as_of or today(), kind, in_base)


def generate_reminders(db: Session, ctx: CompanyContext, as_of: date | None = None,
                       min_days: int = 1, channel: str = "email") -> list[CollectionReminder]:
    """Cria lembretes (rascunho) para cada cliente com dívida vencida há pelo menos `min_days` dias.
    Não duplica: salta clientes que já tenham um lembrete em rascunho para a mesma data."""
    as_of = as_of or today()
    existing = set(db.scalars(select(CollectionReminder.customer_id).where(
        CollectionReminder.company_id == ctx.company.id, CollectionReminder.as_of == as_of,
        CollectionReminder.status == "draft")))
    created: list[CollectionReminder] = []
    for r in _aging_rows(db, ctx, as_of, "receivable"):
        if r["overdue"] <= 0 or r["max_days"] < min_days or r["party_id"] in existing:
            continue
        reminder = CollectionReminder(
            tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, customer_id=r["party_id"],
            customer_name=r["party_name"], as_of=as_of, level=_level_for(r["max_days"]),
            amount_overdue=money(r["overdue"]), oldest_due_date=r["oldest_due"], max_days_overdue=r["max_days"],
            open_items_count=r["overdue_count"], channel=channel, status="draft", created_by=ctx.user.id,
        )
        db.add(reminder)
        created.append(reminder)
    db.flush()
    _log(db, ctx, "generate", "collection_reminders", ctx.company.id, {"as_of": as_of.isoformat(), "created": len(created)})
    return created


def mark_reminder_sent(db: Session, ctx: CompanyContext, reminder: CollectionReminder) -> CollectionReminder:
    if reminder.status == "sent":
        return reminder
    if reminder.status != "draft":
        raise AppError("accounts.reminder_state", "Só se envia um lembrete em rascunho.", 409)
    reminder.status, reminder.sent_at, reminder.sent_by = "sent", utcnow(), ctx.user.id
    _log(db, ctx, "send", "collection_reminder", reminder.id, {"customer_id": reminder.customer_id})
    return reminder


def cancel_reminder(db: Session, ctx: CompanyContext, reminder: CollectionReminder) -> CollectionReminder:
    if reminder.status == "cancelled":
        return reminder
    reminder.status = "cancelled"
    _log(db, ctx, "cancel", "collection_reminder", reminder.id, None)
    return reminder
