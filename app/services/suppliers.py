"""Contactos, dados bancários e avaliação de fornecedores (doc. mestre §7)."""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    GoodsReceipt,
    PurchaseOrder,
    PurchaseReturn,
    QuotationSupplier,
    Supplier,
    SupplierBankAccount,
    SupplierContact,
    SupplierEvaluation,
)
from app.services.purchasing import _log

ZERO, HUNDRED = Decimal(0), Decimal(100)
CRITERIA = ("delivery_score", "quality_score", "price_score", "service_score")


def _pct(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# Contactos e contas bancárias
# ---------------------------------------------------------------------------
def records_of(db: Session, model, supplier: Supplier) -> list:
    return list(db.scalars(select(model).where(model.supplier_id == supplier.id).order_by(model.created_at)))


def _only_primary(db: Session, obj, others: list) -> None:
    """Há no máximo um principal por fornecedor; o primeiro registo fica principal."""
    others = [o for o in others if o.id != obj.id]
    if obj.is_primary:
        for other in others:
            other.is_primary = False
    elif not others:
        obj.is_primary = True


def _save(db: Session, ctx: CompanyContext, model, entity: str, supplier: Supplier, obj, values: dict):
    others = records_of(db, model, supplier)
    creating = obj is None
    if creating:
        obj = model(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, supplier_id=supplier.id,
                    created_by=ctx.user.id, **values)
        db.add(obj)
        changes = dict(values)
    else:
        changes = {k: [getattr(obj, k), v] for k, v in values.items() if getattr(obj, k) != v}
        for k, v in values.items():
            setattr(obj, k, v)
        obj.updated_by = ctx.user.id
    _only_primary(db, obj, others)
    db.flush()
    _log(db, ctx, "create" if creating else "update", entity, obj.id, {"supplier": supplier.code, **changes})
    return obj


def save_contact(db: Session, ctx: CompanyContext, supplier: Supplier, contact: SupplierContact | None, data) -> SupplierContact:
    if data.receives_quotations and not data.email:
        raise AppError("purchasing.contact_email", "Para receber pedidos de cotação, o contacto precisa de email.", 422, "email")
    return _save(db, ctx, SupplierContact, "supplier_contact", supplier, contact, data.model_dump())


def _iban(raw: str) -> str:
    """IBAN sem espaços, com os dígitos de controlo conferidos (ISO 13616). Em Angola tem 25 caracteres."""
    iban = "".join(raw.split()).upper()
    valid = (15 <= len(iban) <= 34 and iban.isascii() and iban.isalnum() and iban[:2].isalpha() and iban[2:4].isdigit()
             and int("".join(str(int(c, 36)) for c in iban[4:] + iban[:4])) % 97 == 1)
    if not valid or (iban.startswith("AO") and len(iban) != 25):
        raise AppError("purchasing.iban", "O IBAN não é válido: confirme os números.", 422, "iban")
    return iban


def save_bank_account(db: Session, ctx: CompanyContext, supplier: Supplier, account: SupplierBankAccount | None,
                      data) -> SupplierBankAccount:
    values = data.model_dump()
    values["iban"] = _iban(data.iban) if data.iban else None
    values["currency"] = (data.currency or supplier.currency).upper()
    if not values["iban"] and not data.account_number:
        raise AppError("purchasing.bank_account", "Indique o IBAN ou o número da conta.", 422, "iban")
    return _save(db, ctx, SupplierBankAccount, "supplier_bank_account", supplier, account, values)


def remove(db: Session, ctx: CompanyContext, entity: str, supplier: Supplier, obj) -> None:
    label = getattr(obj, "iban", None) or getattr(obj, "account_number", None) or getattr(obj, "name", None)
    _log(db, ctx, "delete", entity, obj.id, {"supplier": supplier.code, "record": label})
    rest = [o for o in records_of(db, type(obj), supplier) if o.id != obj.id]
    if obj.is_primary and rest:
        rest[0].is_primary = True
    db.delete(obj)


# ---------------------------------------------------------------------------
# Desempenho e avaliação
# ---------------------------------------------------------------------------
def performance(db: Session, ctx: CompanyContext, supplier: Supplier, date_from: date | None, date_to: date | None) -> dict:
    """O que os documentos dizem do fornecedor no período: prazos, devoluções e respostas a cotações."""
    date_to = date_to or today()
    date_from = date_from or date(date_to.year, 1, 1)
    if date_from > date_to:
        raise AppError("purchasing.bad_period", "A data inicial é posterior à final.", 422, "date_from")
    receipts = on_time = 0
    late_days: list[int] = []
    received = ZERO
    for receipt, expected in db.execute(
            select(GoodsReceipt, PurchaseOrder.expected_date).join(PurchaseOrder, GoodsReceipt.order_id == PurchaseOrder.id)
            .where(GoodsReceipt.company_id == ctx.company.id, GoodsReceipt.supplier_id == supplier.id,
                   GoodsReceipt.status == "confirmed", GoodsReceipt.receipt_date.between(date_from, date_to))):
        receipts += 1
        received += sum((ln.quantity for ln in receipt.lines), ZERO)
        if expected and receipt.receipt_date > expected:
            late_days.append((receipt.receipt_date - expected).days)
        elif expected:
            on_time += 1
    returned = sum((ln.quantity for ret in db.scalars(select(PurchaseReturn).where(
        PurchaseReturn.company_id == ctx.company.id, PurchaseReturn.supplier_id == supplier.id,
        PurchaseReturn.status == "confirmed", PurchaseReturn.return_date.between(date_from, date_to)))
        for ln in ret.lines), ZERO)
    invitations = db.scalars(select(QuotationSupplier.status).where(QuotationSupplier.supplier_id == supplier.id)).all()
    dated = on_time + len(late_days)
    return {
        "supplier_id": supplier.id, "date_from": date_from, "date_to": date_to, "receipts": receipts,
        "receipts_on_time": on_time, "receipts_late": len(late_days),
        "average_days_late": _pct(Decimal(sum(late_days)) / len(late_days)) if late_days else ZERO,
        "quantity_received": received, "quantity_returned": returned,
        "quotations_invited": len(invitations), "quotations_answered": sum(s == "responded" for s in invitations),
        # sem dados não se inventa uma nota
        "delivery_score": _pct(HUNDRED * on_time / dated) if dated else None,
        "quality_score": _pct(max(HUNDRED * (received - returned) / received, ZERO)) if received else None,
    }


def evaluate(db: Session, ctx: CompanyContext, supplier: Supplier, data) -> SupplierEvaluation:
    """Regista a avaliação. Prazo e qualidade, se omitidos, saem do desempenho do período."""
    measured = performance(db, ctx, supplier, data.period_start, data.period_end)
    scores = {c: getattr(data, c) for c in CRITERIA}
    for c in ("delivery_score", "quality_score"):
        if scores[c] is None:
            scores[c] = measured[c]
    given = [s for s in scores.values() if s is not None]
    if not given:
        raise AppError("purchasing.evaluation_empty",
                       "Não há recepções no período para calcular a nota: indique pelo menos uma.", 422)
    evaluation = SupplierEvaluation(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, supplier_id=supplier.id,
        period_start=measured["date_from"], period_end=measured["date_to"], score=_pct(sum(given, ZERO) / len(given)),
        comments=data.comments, created_by=ctx.user.id, **scores)
    db.add(evaluation)
    db.flush()
    _log(db, ctx, "create", "supplier_evaluation", evaluation.id, {"supplier": supplier.code, "score": str(evaluation.score)})
    return evaluation


def latest_score(db: Session, supplier_id: str) -> Decimal | None:
    return db.scalar(select(SupplierEvaluation.score).where(SupplierEvaluation.supplier_id == supplier_id)
                     .order_by(SupplierEvaluation.period_end.desc(), SupplierEvaluation.created_at.desc()).limit(1))


def quotation_emails(db: Session, supplier: Supplier) -> list[str]:
    """Para onde vão os pedidos de cotação: os contactos marcados ou, sem nenhum, o email do fornecedor."""
    marked = [c.email for c in records_of(db, SupplierContact, supplier) if c.receives_quotations and c.email]
    return list(dict.fromkeys(marked or ([supplier.email] if supplier.email else [])))
