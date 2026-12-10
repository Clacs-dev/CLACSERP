from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.database import get_db
from app.core.deps import CompanyContext, get_company_context, require_permission
from app.models import ExchangeRate
from app.schemas.common import Page
from app.schemas.exchange import ConversionOut, RateIn, RateOut
from app.services import exchange as svc

router = APIRouter(prefix="/exchange-rates", tags=["Taxas de câmbio"])

READ = require_permission("exchange.rates.read")
WRITE = require_permission("exchange.rates.write")


@router.get("", response_model=Page[RateOut], summary="Listar taxas de câmbio")
def list_rates(
    currency: str | None = Query(None, description="Filtrar por moeda (ISO 4217)"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(ExchangeRate).where(ExchangeRate.company_id == ctx.company.id)
    if currency:
        query = query.where(ExchangeRate.currency == currency.strip().upper())
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(
        query.order_by(ExchangeRate.currency, ExchangeRate.rate_date.desc())
        .offset((page - 1) * size).limit(size)
    ).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.get("/convert", response_model=ConversionOut, summary="Converter um montante para a moeda base")
def convert(
    amount: Decimal = Query(..., gt=0),
    currency: str = Query(..., min_length=3, max_length=3),
    on: date | None = Query(None, description="Data da taxa (por defeito, hoje)"),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    on_date = on or today()
    rate = svc.get_rate(db, ctx.company, currency, on_date)
    base = ctx.company.base_currency.upper()
    return ConversionOut(
        amount=amount, currency=currency.strip().upper(), base_currency=base, on_date=on_date,
        rate=rate, amount_base=svc.convert_to_base(db, ctx.company, amount, currency, on_date),
    )


@router.post("", response_model=RateOut, status_code=status.HTTP_201_CREATED,
             summary="Registar ou atualizar uma taxa de câmbio")
def set_rate(data: RateIn, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    obj = svc.set_rate(db, ctx, data.currency, data.rate, data.rate_date, data.source, data.notes)
    db.commit()
    db.refresh(obj)
    return obj


@router.delete("/{rate_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Eliminar uma taxa de câmbio")
def delete_rate(rate_id: str, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    svc.delete_rate(db, ctx, rate_id)
    db.commit()
