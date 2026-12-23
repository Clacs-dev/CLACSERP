"""Regras de negócio das taxas de câmbio (multimoeda).

`set_rate` regista/atualiza a taxa de uma moeda para a moeda base da empresa numa data.
`get_rate` devolve a taxa válida numa data (a mais recente com data ≤ pedida); a moeda base vale 1.
`convert_to_base` converte um montante para a moeda base da empresa.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import ExchangeRate
from app.services import audit
from app.services import currency as currency_svc


def _norm(currency: str | None, fallback: str = "") -> str:
    return (currency or fallback).strip().upper()


def _log(db, ctx, action, entity_id, changes=None):
    audit.record(db, action=action, entity="ExchangeRate", entity_id=entity_id,
                 tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, user_id=ctx.user.id, changes=changes)


def set_rate(db: Session, ctx: CompanyContext, currency: str, rate: Decimal,
             rate_date: date | None = None, source: str | None = None, notes: str | None = None) -> ExchangeRate:
    base = _norm(ctx.company.base_currency)
    currency = _norm(currency)
    if currency == base:
        raise AppError("exchange.base_currency", f"A moeda base ({base}) não precisa de taxa de câmbio.", 422, "currency")
    if currency_svc.get_active(db, ctx.company.id, currency) is None:
        raise AppError("exchange.currency",
                       f"Moeda {currency} não está registada (ou está inactiva) nesta empresa.", 422, "currency")
    rate = Decimal(rate)
    if rate <= 0:
        raise AppError("exchange.rate", "A taxa de câmbio tem de ser maior que zero.", 422, "rate")
    rate_date = rate_date or today()

    existing = db.scalar(select(ExchangeRate).where(
        ExchangeRate.company_id == ctx.company.id,
        ExchangeRate.currency == currency,
        ExchangeRate.rate_date == rate_date,
    ))
    if existing is not None:
        existing.rate = rate
        existing.base_currency = base
        existing.source = source
        existing.notes = notes
        db.flush()
        _log(db, ctx, "exchange.update", existing.id, {"currency": currency, "rate": str(rate)})
        return existing

    obj = ExchangeRate(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id,
                       currency=currency, base_currency=base, rate_date=rate_date,
                       rate=rate, source=source, notes=notes)
    db.add(obj)
    db.flush()
    _log(db, ctx, "exchange.create", obj.id, {"currency": currency, "rate": str(rate)})
    return obj


def delete_rate(db: Session, ctx: CompanyContext, rate_id: str) -> None:
    from app.services.lookup import get_in_company
    obj = get_in_company(db, ExchangeRate, rate_id, ctx.company.id, "Taxa de câmbio")
    db.delete(obj)
    db.flush()
    _log(db, ctx, "exchange.delete", rate_id)


def get_rate(db: Session, company, currency: str | None, on_date: date | None = None) -> Decimal:
    """Taxa de `currency`→moeda base válida em `on_date` (a mais recente com data ≤ on_date).
    A moeda base devolve 1. Sem taxa disponível → AppError 422."""
    base = _norm(company.base_currency)
    currency = _norm(currency, base)
    if currency == base:
        return Decimal(1)
    on_date = on_date or today()
    row = db.scalar(select(ExchangeRate).where(
        ExchangeRate.company_id == company.id,
        ExchangeRate.currency == currency,
        ExchangeRate.rate_date <= on_date,
    ).order_by(ExchangeRate.rate_date.desc()).limit(1))
    if row is None:
        raise AppError("exchange.not_found",
                       f"Sem taxa de câmbio para {currency}→{base} até {on_date.isoformat()}.", 422, "currency")
    return row.rate


def document_rate(db: Session, company, currency: str | None, given: Decimal | None, on_date: date | None) -> Decimal:
    """Câmbio a fixar num documento: 1 na moeda base; senão o indicado ou a taxa registada para a data (422 sem ela)."""
    if _norm(currency, company.base_currency) == _norm(company.base_currency):
        return Decimal(1)
    return Decimal(given) if given is not None else get_rate(db, company, currency, on_date)


def convert_to_base(db: Session, company, amount: Decimal, currency: str | None,
                    on_date: date | None = None) -> Decimal:
    """Converte `amount` (em `currency`) para a moeda base, arredondado às casas decimais da moeda base."""
    rate = get_rate(db, company, currency, on_date)
    places = currency_svc.decimal_places(db, company.id, _norm(company.base_currency))
    return (Decimal(amount) * rate).quantize(currency_svc.quantum(places), rounding=ROUND_HALF_UP)
