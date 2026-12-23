from datetime import date

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.core.errors import AppError
from app.models import Account, AccountingPeriod, AccountMapping, FiscalYear, Journal, JournalEntry
from app.models.base import utcnow
from app.schemas.accounting import (
    AccountIn,
    AccountOut,
    EntryIn,
    EntryOut,
    FinancialStatementsOut,
    FiscalYearIn,
    FiscalYearOut,
    JournalIn,
    JournalOut,
    MappingIn,
    MappingOut,
    PeriodIn,
    PeriodOut,
    ReasonIn,
    LedgerOut,
    TrialBalanceRow,
)
from app.schemas.common import Page
from app.services import accounting as svc
from app.services import fiscalyear as fy_svc
from app.services.lookup import ensure_unique_code, get_in_company

router = APIRouter(prefix="/accounting", tags=["Contabilidade"])

READ = require_permission("accounting.read")
CONFIG = require_permission("accounting.config.write")
ENTRIES = require_permission("accounting.entries.write")


def _commit(db, obj):
    db.commit()
    db.refresh(obj)
    return obj


# ---------------------------------------------------------------------------
# Plano de contas
# ---------------------------------------------------------------------------
@router.get("/accounts", response_model=list[AccountOut], summary="Listar contas (plano de contas)")
def list_accounts(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return db.scalars(select(Account).where(Account.company_id == ctx.company.id).order_by(Account.code)).all()


@router.post("/accounts", response_model=AccountOut, status_code=status.HTTP_201_CREATED, summary="Criar conta")
def create_account(data: AccountIn, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    ensure_unique_code(db, Account, ctx.company.id, data.code, "conta")
    acc = Account(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id, **data.model_dump())
    db.add(acc)
    return _commit(db, acc)


@router.patch("/accounts/{account_id}", response_model=AccountOut, summary="Editar conta")
def update_account(account_id: str, data: AccountIn, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    acc = get_in_company(db, Account, account_id, ctx.company.id, "Conta")
    ensure_unique_code(db, Account, ctx.company.id, data.code, "conta", exclude_id=acc.id)
    for f, v in data.model_dump().items():
        setattr(acc, f, v)
    acc.updated_by = ctx.user.id
    return _commit(db, acc)


# ---------------------------------------------------------------------------
# Diários
# ---------------------------------------------------------------------------
@router.get("/journals", response_model=list[JournalOut], summary="Listar diários")
def list_journals(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return db.scalars(select(Journal).where(Journal.company_id == ctx.company.id).order_by(Journal.code)).all()


@router.post("/journals", response_model=JournalOut, status_code=status.HTTP_201_CREATED, summary="Criar diário")
def create_journal(data: JournalIn, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    ensure_unique_code(db, Journal, ctx.company.id, data.code, "diário")
    j = Journal(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id, **data.model_dump())
    db.add(j)
    return _commit(db, j)


# ---------------------------------------------------------------------------
# Exercícios económicos
# ---------------------------------------------------------------------------
@router.get("/fiscal-years", response_model=list[FiscalYearOut], summary="Listar exercícios")
def list_fiscal_years(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return db.scalars(select(FiscalYear).where(FiscalYear.company_id == ctx.company.id)
                      .order_by(FiscalYear.code.desc())).all()


@router.post("/fiscal-years", response_model=FiscalYearOut, status_code=status.HTTP_201_CREATED,
             summary="Criar exercício (gera os 12 períodos mensais)")
def create_fiscal_year(data: FiscalYearIn, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    fy = fy_svc.create_fiscal_year(db, ctx, data.year, data.name, data.generate_periods)
    return _commit(db, fy)


@router.get("/fiscal-years/{fid}/periods", response_model=list[PeriodOut], summary="Períodos de um exercício")
def fiscal_year_periods(fid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    fy = get_in_company(db, FiscalYear, fid, ctx.company.id, "Exercício")
    return db.scalars(select(AccountingPeriod).where(
        AccountingPeriod.company_id == ctx.company.id, AccountingPeriod.fiscal_year_id == fy.id)
        .order_by(AccountingPeriod.start_date)).all()


@router.post("/fiscal-years/{fid}/close", response_model=FiscalYearOut,
             summary="Fechar exercício (fecha os seus períodos; bloqueia novos lançamentos)")
def close_fiscal_year(fid: str, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    fy = get_in_company(db, FiscalYear, fid, ctx.company.id, "Exercício")
    return _commit(db, fy_svc.close_fiscal_year(db, ctx, fy))


@router.post("/fiscal-years/{fid}/reopen", response_model=FiscalYearOut,
             summary="Reabrir exercício (reabre os seus períodos)")
def reopen_fiscal_year(fid: str, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    fy = get_in_company(db, FiscalYear, fid, ctx.company.id, "Exercício")
    return _commit(db, fy_svc.reopen_fiscal_year(db, ctx, fy))


# ---------------------------------------------------------------------------
# Períodos
# ---------------------------------------------------------------------------
@router.get("/periods", response_model=list[PeriodOut], summary="Listar períodos")
def list_periods(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return db.scalars(select(AccountingPeriod).where(AccountingPeriod.company_id == ctx.company.id)
                      .order_by(AccountingPeriod.start_date)).all()


@router.post("/periods", response_model=PeriodOut, status_code=status.HTTP_201_CREATED, summary="Criar período")
def create_period(data: PeriodIn, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    ensure_unique_code(db, AccountingPeriod, ctx.company.id, data.code, "período")
    if data.end_date < data.start_date:
        raise AppError("accounting.period_dates", "A data final é anterior à inicial.", 422, "end_date")
    p = AccountingPeriod(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id, **data.model_dump())
    db.add(p)
    return _commit(db, p)


@router.post("/periods/{pid}/close", response_model=PeriodOut, summary="Fechar período")
def close_period(pid: str, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    p = get_in_company(db, AccountingPeriod, pid, ctx.company.id, "Período")
    p.status, p.closed_at, p.closed_by = "closed", utcnow(), ctx.user.id
    return _commit(db, p)


@router.post("/periods/{pid}/reopen", response_model=PeriodOut, summary="Reabrir período")
def reopen_period(pid: str, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    p = get_in_company(db, AccountingPeriod, pid, ctx.company.id, "Período")
    p.status, p.closed_at, p.closed_by = "open", None, None
    return _commit(db, p)


# ---------------------------------------------------------------------------
# Mapeamento de contas
# ---------------------------------------------------------------------------
@router.get("/mapping", response_model=MappingOut | None, summary="Consultar mapeamento de contas")
def get_mapping(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return db.scalar(select(AccountMapping).where(AccountMapping.company_id == ctx.company.id))


@router.put("/mapping", response_model=MappingOut, summary="Definir mapeamento de contas")
def set_mapping(data: MappingIn, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    m = db.scalar(select(AccountMapping).where(AccountMapping.company_id == ctx.company.id))
    if m is None:
        m = AccountMapping(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, **data.model_dump())
        db.add(m)
    else:
        for f, v in data.model_dump().items():
            setattr(m, f, v)
    return _commit(db, m)


# ---------------------------------------------------------------------------
# Lançamentos
# ---------------------------------------------------------------------------
def _entry(db, ctx, eid) -> JournalEntry:
    return get_in_company(db, JournalEntry, eid, ctx.company.id, "Lançamento")


@router.get("/entries", response_model=Page[EntryOut], summary="Listar lançamentos")
def list_entries(
    journal_id: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(JournalEntry).where(JournalEntry.company_id == ctx.company.id)
    if journal_id:
        query = query.where(JournalEntry.journal_id == journal_id)
    if status_:
        query = query.where(JournalEntry.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(JournalEntry.entry_date.desc(), JournalEntry.created_at.desc())
                      .offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.get("/entries/{eid}", response_model=EntryOut, summary="Consultar lançamento")
def get_entry(eid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _entry(db, ctx, eid)


@router.post("/entries", response_model=EntryOut, status_code=status.HTTP_201_CREATED, summary="Criar lançamento (rascunho)")
def create_entry(data: EntryIn, ctx: CompanyContext = Depends(ENTRIES), db: Session = Depends(get_db)):
    return _commit(db, svc.create_entry(db, ctx, data))


@router.post("/entries/{eid}/post", response_model=EntryOut, summary="Lançar (requer período aberto e equilíbrio)")
def post_entry(eid: str, ctx: CompanyContext = Depends(ENTRIES), db: Session = Depends(get_db)):
    return _commit(db, svc.post_entry(db, ctx, _entry(db, ctx, eid)))


@router.post("/entries/{eid}/cancel", response_model=EntryOut, summary="Anular lançamento")
def cancel_entry(eid: str, data: ReasonIn, ctx: CompanyContext = Depends(ENTRIES), db: Session = Depends(get_db)):
    return _commit(db, svc.cancel_entry(db, ctx, _entry(db, ctx, eid), data.reason))


@router.post("/sync", summary="Lançar automaticamente as facturas (vendas/compras) ainda por contabilizar")
def sync(ctx: CompanyContext = Depends(ENTRIES), db: Session = Depends(get_db)):
    posted = svc.sync(db, ctx)
    db.commit()
    return {"posted": posted}


# ---------------------------------------------------------------------------
# Relatórios
# ---------------------------------------------------------------------------
@router.get("/trial-balance", response_model=list[TrialBalanceRow], summary="Balancete (lançamentos efectuados)")
def trial_balance(
    date_from: date | None = None, date_to: date | None = None,
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    return svc.trial_balance(db, ctx, date_from, date_to)


@router.get("/accounts/{account_id}/ledger", response_model=LedgerOut,
            summary="Extracto (razão) de uma conta; numa conta agregadora junta as subcontas")
def account_ledger(
    account_id: str,
    date_from: date | None = Query(None, description="Por omissão, o início do exercício"),
    date_to: date | None = Query(None, description="Por omissão, hoje"),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    return svc.account_ledger(db, ctx, account_id, date_from, date_to)


@router.get("/financial-statements", response_model=FinancialStatementsOut,
            summary="Demonstração de Resultados (no período) e Balanço (acumulado até à data)")
def financial_statements(
    date_from: date | None = None, date_to: date | None = None,
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    return svc.financial_statements(db, ctx, date_from, date_to)
