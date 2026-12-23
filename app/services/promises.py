"""Promessas de pagamento de clientes (doc. mestre §5.6).

O estado não se marca à mão: sai do que a factura já recebeu desde a promessa.
- `kept`: foi liquidado pelo menos o prometido (mesmo que depois da data);
- `broken`: passou a data e falta dinheiro;
- `pending`: ainda está dentro do prazo;
- `cancelled`: anulada.
"""

from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import OpenItem, PaymentPromise
from app.models.base import utcnow
from app.services.accounts import _log
from app.services.lookup import get_in_company

ZERO = Decimal(0)


def _order(p: PaymentPromise):
    return p.promised_date, p.created_at.replace(tzinfo=None)


def _states(item: OpenItem, promises: list[PaymentPromise]) -> list[dict]:
    """Estado e valor em falta de cada promessa de uma factura.

    Várias promessas para a mesma factura são prestações: o dinheiro cumpre primeiro a que vence antes.
    Uma promessa feita depois de outra ter falhado substitui-a, não se soma a ela.
    """
    out, active = [], []
    for p in sorted(promises, key=_order):
        if p.cancelled_at is not None:
            out.append({"promise": p, "item": item, "status": "cancelled", "missing": ZERO})
            continue
        start = max([p.settled_before] + [level for previous, level in active if previous.promised_date >= p.made_on])
        level = start + p.amount
        active.append((p, level))
        missing = min(max(level - item.settled_amount, ZERO), p.amount)
        status = "kept" if not missing else "broken" if p.promised_date < today() else "pending"
        out.append({"promise": p, "item": item, "status": status, "missing": missing})
    return out


def states(db: Session, company_id: str, customer_id: str | None = None, open_item_id: str | None = None) -> list[dict]:
    query = select(PaymentPromise, OpenItem).join(OpenItem, PaymentPromise.open_item_id == OpenItem.id).where(
        PaymentPromise.company_id == company_id)
    if customer_id:
        query = query.where(PaymentPromise.customer_id == customer_id)
    if open_item_id:
        query = query.where(PaymentPromise.open_item_id == open_item_id)
    groups: dict[str, tuple[OpenItem, list]] = {}
    for promise, item in db.execute(query).all():
        groups.setdefault(item.id, (item, []))[1].append(promise)
    rows = [row for item, promises in groups.values() for row in _states(item, promises)]
    return sorted(rows, key=lambda r: _order(r["promise"]))


def pending_by_item(db: Session, company_id: str) -> dict[str, list[tuple]]:
    """Promessas ainda dentro do prazo, por documento: [(data, valor em falta)]. Para a previsão de caixa."""
    found = defaultdict(list)
    for r in states(db, company_id):
        if r["status"] == "pending":
            found[r["item"].id].append((r["promise"].promised_date, r["missing"]))
    return found


def out(row: dict) -> dict:
    p, item = row["promise"], row["item"]
    return {"id": p.id, "customer_id": p.customer_id, "customer_name": p.customer_name, "open_item_id": p.open_item_id,
            "source_doc_number": item.source_doc_number, "currency": item.currency, "made_on": p.made_on,
            "promised_date": p.promised_date, "amount": p.amount, "missing": row["missing"], "status": row["status"],
            "contact": p.contact, "notes": p.notes, "cancel_reason": p.cancel_reason}


def one(db: Session, promise: PaymentPromise) -> dict:
    rows = states(db, promise.company_id, open_item_id=promise.open_item_id)
    return out(next(r for r in rows if r["promise"].id == promise.id))


def create(db: Session, ctx: CompanyContext, data) -> PaymentPromise:
    item = get_in_company(db, OpenItem, data.open_item_id, ctx.company.id, "Documento em aberto", "open_item_id")
    balance = item.original_amount - item.settled_amount
    if item.kind != "receivable" or balance <= 0:
        raise AppError("accounts.promise_document", "Só se regista promessa sobre uma factura de cliente por liquidar.",
                       422, "open_item_id")
    if data.promised_date < today():
        raise AppError("accounts.promise_date", "A data prometida não pode ser passada.", 422, "promised_date")
    waiting = sum((r["missing"] for r in states(db, ctx.company.id, open_item_id=item.id) if r["status"] == "pending"), ZERO)
    if waiting + data.amount > balance:
        raise AppError("accounts.promise_amount",
                       f"O saldo é {balance} e já há {waiting} prometidos: reduza o valor ou anule a promessa anterior.",
                       409, "amount")
    promise = PaymentPromise(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, customer_id=item.party_id,
        customer_name=item.party_name, open_item_id=item.id, made_on=today(), promised_date=data.promised_date,
        amount=data.amount, settled_before=item.settled_amount, contact=data.contact, notes=data.notes,
        created_by=ctx.user.id)
    db.add(promise)
    db.flush()
    _log(db, ctx, "create", "payment_promise", promise.id,
         {"document": item.source_doc_number, "amount": str(promise.amount), "date": promise.promised_date.isoformat()})
    return promise


def cancel(db: Session, ctx: CompanyContext, promise: PaymentPromise, reason: str | None) -> PaymentPromise:
    if promise.cancelled_at is None:
        promise.cancelled_at, promise.cancel_reason, promise.updated_by = utcnow(), reason, ctx.user.id
        _log(db, ctx, "cancel", "payment_promise", promise.id, None, reason)
    return promise
