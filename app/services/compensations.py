"""Compensação de documentos do mesmo parceiro (doc. mestre §5): nota de crédito ↔ factura.

Não há movimento de dinheiro nem lançamento contabilístico: a factura e a nota de crédito já estão ambas na
conta do parceiro, cujo saldo fica igual. A compensação só regista que uma liquida a outra.
"""

from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import Compensation, CompensationLine, OpenItem
from app.models.base import utcnow
from app.services import treasury
from app.services.accounts import _log, _party, _reflect_sales_status
from app.services.lookup import get_in_company
from app.services.series import allocate_number, ensure_series

ZERO = Decimal(0)


def _settle(db: Session, item: OpenItem, amount: Decimal) -> None:
    """Soma `amount` (com o sinal do documento) ao valor liquidado."""
    item.settled_amount = item.settled_amount + amount
    if item.settled_amount == item.original_amount:
        item.status = "settled"
    else:
        item.status = "partially_settled" if item.settled_amount else "open"
    _reflect_sales_status(db, item)


def create(db: Session, ctx: CompanyContext, data) -> Compensation:
    _, party_name, _ = _party(db, ctx, "receipt" if data.kind == "receivable" else "payment", data.party_id)
    ids = [d.open_item_id for d in data.documents]
    if len(set(ids)) != len(ids):
        raise AppError("accounts.duplicate_document", "O mesmo documento aparece mais do que uma vez.", 422, "documents")
    pairs = []
    for d in data.documents:
        item = get_in_company(db, OpenItem, d.open_item_id, ctx.company.id, "Documento em aberto", "documents")
        if item.kind != data.kind or item.party_id != data.party_id:
            raise AppError("accounts.wrong_party", f"O documento {item.source_doc_number} é de outra conta.", 422, "documents")
        balance = item.original_amount - item.settled_amount
        if d.amount > abs(balance):
            raise AppError("accounts.over_allocation",
                           f"O valor {d.amount} excede o saldo {abs(balance)} do documento {item.source_doc_number}.",
                           409, "documents")
        pairs.append((item, d.amount if balance > 0 else -d.amount))

    currencies = {item.currency.upper() for item, _ in pairs}
    if len(currencies) > 1:
        raise AppError("accounts.currency_mismatch", "Só se compensam documentos na mesma moeda.", 422, "documents")
    debits = sum((a for _, a in pairs if a > 0), ZERO)
    credits = -sum((a for _, a in pairs if a < 0), ZERO)
    if not debits or debits != credits:
        raise AppError("accounts.compensation_unbalanced",
                       f"As facturas somam {debits} e as notas de crédito {credits}: têm de ser iguais.", 422, "documents")
    on = data.compensation_date or today()
    if on > today() or on < max(item.issue_date for item, _ in pairs):
        raise AppError("accounts.compensation_date",
                       "A data não pode ser futura nem anterior à dos documentos.", 422, "compensation_date")

    comp = Compensation(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, kind=data.kind,
                        party_id=data.party_id, party_name=party_name, compensation_date=on, currency=currencies.pop(),
                        amount=debits, status="confirmed", notes=data.notes, created_by=ctx.user.id)
    for item, amount in pairs:
        _settle(db, item, amount)
        comp.lines.append(CompensationLine(open_item_id=item.id, source_doc_number=item.source_doc_number, amount=amount))
    allocated = allocate_number(
        db, ensure_series(db, ctx.company.id, ctx.company.tenant_id, "CMP", on.year), ctx.company.id)
    comp.number, comp.doc_number = allocated.number, allocated.formatted
    db.add(comp)
    db.flush()
    _log(db, ctx, "create", "compensation", comp.id, {"doc_number": comp.doc_number, "amount": str(comp.amount)})
    return comp


def reverse(db: Session, ctx: CompanyContext, comp: Compensation, reason: str, on: date | None = None) -> Compensation:
    if comp.status == "reversed":
        return comp
    comp.reversal_date = treasury.reversal_day(comp.compensation_date, on)
    for line in comp.lines:
        _settle(db, db.get(OpenItem, line.open_item_id), -line.amount)
    comp.status, comp.reversed_at, comp.reversed_by, comp.reversal_reason = "reversed", utcnow(), ctx.user.id, reason
    _log(db, ctx, "reverse", "compensation", comp.id, {"doc_number": comp.doc_number}, reason)
    return comp
