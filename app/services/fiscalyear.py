"""Exercícios económicos (§9).

O exercício é a entidade concreta que delimita o ano contabilístico. Ao criar um exercício geram-se
automaticamente os 12 períodos mensais (respeitando o mês de início do exercício da empresa,
`Company.fiscal_year_start_month`). Fechar o exercício fecha os seus períodos e impede novos lançamentos;
reabrir volta a permiti-los. O apuramento de resultados de fim de exercício fica para fase posterior
(carece de validação por contabilista).
"""

from datetime import date, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    AccountingPeriod,
    Company,
    DocumentSeries,
    FiscalYear,
    JournalEntry,
    OpenItem,
    SalesDocument,
    Settlement,
    StockMovement,
)
from app.models.base import utcnow
from app.services import audit


def has_movements(db: Session, company_id: str) -> bool:
    """A empresa já tem movimentos (lançamentos, documentos, stock, liquidações, contas correntes)?"""
    for model in (JournalEntry, SalesDocument, StockMovement, Settlement, OpenItem):
        if db.scalar(select(model.id).where(model.company_id == company_id).limit(1)) is not None:
            return True
    return False


def reseed_current_exercise(db: Session, company: Company, created_by: str | None = None) -> FiscalYear:
    """Recria o exercício do ano corrente para refletir o mês de início atual.

    Só deve ser chamado quando a empresa não tem movimentos (ver `has_movements`): apaga os
    exercícios/períodos existentes (sem lançamentos) e volta a semear o ano corrente.
    """
    db.execute(update(DocumentSeries).where(DocumentSeries.company_id == company.id).values(fiscal_year_id=None))
    db.execute(delete(AccountingPeriod).where(AccountingPeriod.company_id == company.id))
    db.execute(delete(FiscalYear).where(FiscalYear.company_id == company.id))
    db.flush()
    fy = seed_fiscal_year(db, company, created_by=created_by)
    db.execute(update(DocumentSeries).where(
        DocumentSeries.company_id == company.id, DocumentSeries.fiscal_year == int(fy.code),
    ).values(fiscal_year_id=fy.id))
    return fy


def _add_months(d: date, n: int) -> date:
    """Primeiro dia do mês `n` meses depois de `d` (que se assume no dia 1)."""
    m = d.month - 1 + n
    return date(d.year + m // 12, m % 12 + 1, 1)


def _year_bounds(company: Company, year: int) -> tuple[date, date]:
    """Datas de início/fim do exercício, conforme o mês de início do exercício da empresa."""
    start = date(year, company.fiscal_year_start_month or 1, 1)
    return start, _add_months(start, 12) - timedelta(days=1)


def _generate_periods(db: Session, company: Company, fy: FiscalYear, start_date: date, created_by: str | None) -> None:
    taken = set(db.scalars(select(AccountingPeriod.code).where(AccountingPeriod.company_id == company.id)))
    for k in range(12):
        p_start = _add_months(start_date, k)
        p_end = _add_months(start_date, k + 1) - timedelta(days=1)
        p_code = f"{p_start.year}-{p_start.month:02d}"
        if p_code in taken:
            continue
        db.add(AccountingPeriod(
            tenant_id=company.tenant_id, company_id=company.id, created_by=created_by,
            code=p_code, fiscal_year_id=fy.id, start_date=p_start, end_date=p_end, status="open",
        ))


def seed_fiscal_year(db: Session, company: Company, year: int | None = None, created_by: str | None = None) -> FiscalYear:
    """Cria o exercício concreto do ano (com os 12 períodos mensais) para uma empresa. Idempotente.
    Usado no arranque de cada empresa (seed) — não exige contexto de utilizador."""
    year = year or date.today().year
    fy = db.scalar(select(FiscalYear).where(FiscalYear.company_id == company.id, FiscalYear.code == str(year)))
    if fy is not None:
        return fy
    start_date, end_date = _year_bounds(company, year)
    fy = FiscalYear(tenant_id=company.tenant_id, company_id=company.id, created_by=created_by,
                    code=str(year), name=f"Exercício {year}", start_date=start_date, end_date=end_date, status="open")
    db.add(fy)
    db.flush()
    _generate_periods(db, company, fy, start_date, created_by)
    db.flush()
    return fy


def _log(db, ctx, action, entity_id, changes=None):
    audit.record(db, action=action, entity="FiscalYear", entity_id=entity_id,
                 tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, user_id=ctx.user.id, changes=changes)


def create_fiscal_year(db: Session, ctx: CompanyContext, year: int,
                       name: str | None = None, generate_periods: bool = True) -> FiscalYear:
    code = str(year)
    exists = db.scalar(select(FiscalYear).where(
        FiscalYear.company_id == ctx.company.id, FiscalYear.code == code))
    if exists is not None:
        raise AppError("accounting.fiscal_year_exists", f"O exercício {code} já existe.", 409, "year")

    start_date, end_date = _year_bounds(ctx.company, year)

    # Períodos não devem sobrepor-se (o lançamento resolve o período pela data). Se existir um período
    # avulso sobreposto (ex.: um anual legado) sem lançamentos, é substituído; com lançamentos, pára-se.
    if generate_periods:
        overlapping = db.scalars(select(AccountingPeriod).where(
            AccountingPeriod.company_id == ctx.company.id,
            AccountingPeriod.fiscal_year_id.is_(None),
            AccountingPeriod.start_date <= end_date,
            AccountingPeriod.end_date >= start_date,
        )).all()
        for p in overlapping:
            has_entries = db.scalar(select(JournalEntry.id).where(
                JournalEntry.company_id == ctx.company.id,
                JournalEntry.entry_date >= p.start_date,
                JournalEntry.entry_date <= p.end_date,
            ).limit(1))
            if has_entries:
                raise AppError("accounting.period_overlap",
                               f"Já existem lançamentos no período {p.code}; associe-o ao exercício manualmente "
                               "em vez de o recriar.", 409, "year")
            db.delete(p)
        db.flush()

    fy = FiscalYear(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id,
                    code=code, name=name or f"Exercício {code}", start_date=start_date, end_date=end_date,
                    status="open")
    db.add(fy)
    db.flush()

    # Liga as séries documentais já existentes deste ano ao exercício concreto.
    db.execute(update(DocumentSeries).where(
        DocumentSeries.company_id == ctx.company.id,
        DocumentSeries.fiscal_year == year,
        DocumentSeries.fiscal_year_id.is_(None),
    ).values(fiscal_year_id=fy.id))

    if generate_periods:
        _generate_periods(db, ctx.company, fy, start_date, ctx.user.id)
    db.flush()
    _log(db, ctx, "create", fy.id, {"code": code, "periods": generate_periods})
    return fy


def _periods(db: Session, ctx: CompanyContext, fy: FiscalYear):
    return db.scalars(select(AccountingPeriod).where(
        AccountingPeriod.company_id == ctx.company.id, AccountingPeriod.fiscal_year_id == fy.id)).all()


def close_fiscal_year(db: Session, ctx: CompanyContext, fy: FiscalYear) -> FiscalYear:
    if fy.status == "closed":
        raise AppError("accounting.fiscal_year_closed", f"O exercício {fy.code} já está fechado.", 409)
    now = utcnow()
    for p in _periods(db, ctx, fy):
        if p.status != "closed":
            p.status, p.closed_at, p.closed_by = "closed", now, ctx.user.id
    fy.status, fy.closed_at, fy.closed_by = "closed", now, ctx.user.id
    db.flush()
    _log(db, ctx, "close", fy.id, {"code": fy.code})
    return fy


def reopen_fiscal_year(db: Session, ctx: CompanyContext, fy: FiscalYear) -> FiscalYear:
    if fy.status == "open":
        raise AppError("accounting.fiscal_year_open", f"O exercício {fy.code} já está aberto.", 409)
    for p in _periods(db, ctx, fy):
        p.status, p.closed_at, p.closed_by = "open", None, None
    fy.status, fy.closed_at, fy.closed_by = "open", None, None
    db.flush()
    _log(db, ctx, "reopen", fy.id, {"code": fy.code})
    return fy
