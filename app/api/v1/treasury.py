from collections import defaultdict
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.core.errors import AppError
from app.models import BankStatement, CashSession, ForecastItem, TreasuryAccount, TreasuryMovement, TreasuryTransfer
from app.schemas.common import Page
from app.schemas.treasury import (
    AccountIn,
    AccountOut,
    BankMovementIn,
    CashCountIn,
    CashMoveIn,
    CashSessionIn,
    CashSessionOut,
    ForecastItemIn,
    ForecastItemOut,
    ForecastOut,
    MatchIn,
    MovementIn,
    MovementOut,
    PositionOut,
    ReasonIn,
    ReversalIn,
    StatementOut,
    StatementSummary,
    TransferIn,
    TransferOut,
    TransferReversalIn,
)
from app.services import cash, forecast, reconciliation
from app.services import treasury as svc
from app.services.lookup import get_in_company

router = APIRouter(prefix="/treasury", tags=["Tesouraria"])

READ = require_permission("treasury.read")
ACC = require_permission("treasury.accounts.write")
MOV = require_permission("treasury.movements.write")
REV = require_permission("treasury.movements.reverse")
TRF = require_permission("treasury.transfers.write")
CASH = require_permission("treasury.cash.write")
REC = require_permission("treasury.reconciliation.write")

MAX_STATEMENT_BYTES = 5 * 1024 * 1024

ZERO = Decimal(0)


def _commit(db, obj):
    db.commit()
    db.refresh(obj)
    return obj


# ---------------------------------------------------------------------------
# Contas e posição
# ---------------------------------------------------------------------------
@router.get("/accounts", response_model=list[AccountOut], summary="Listar contas de tesouraria")
def list_accounts(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return db.scalars(select(TreasuryAccount).where(TreasuryAccount.company_id == ctx.company.id)
                      .order_by(TreasuryAccount.code)).all()


@router.post("/accounts", response_model=AccountOut, status_code=status.HTTP_201_CREATED,
             summary="Criar conta de tesouraria (banco/caixa)")
def create_account(data: AccountIn, ctx: CompanyContext = Depends(ACC), db: Session = Depends(get_db)):
    return _commit(db, svc.create_account(db, ctx, data))


@router.get("/accounts/{account_id}", response_model=AccountOut, summary="Consultar conta de tesouraria")
def get_account(account_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return get_in_company(db, TreasuryAccount, account_id, ctx.company.id, "Conta de tesouraria")


@router.patch("/accounts/{account_id}", response_model=AccountOut, summary="Editar conta de tesouraria")
def update_account(account_id: str, data: AccountIn, ctx: CompanyContext = Depends(ACC), db: Session = Depends(get_db)):
    account = get_in_company(db, TreasuryAccount, account_id, ctx.company.id, "Conta de tesouraria")
    return _commit(db, svc.update_account(db, ctx, account, data))


@router.get("/position", response_model=list[PositionOut], summary="Posição de tesouraria por moeda")
def position(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    rows = db.scalars(select(TreasuryAccount).where(TreasuryAccount.company_id == ctx.company.id,
                                                    TreasuryAccount.status == "active")).all()
    acc: dict[str, dict] = defaultdict(lambda: {"accounts": 0, "balance": ZERO})
    for a in rows:
        acc[a.currency]["accounts"] += 1
        acc[a.currency]["balance"] += a.current_balance
    return [PositionOut(currency=c, accounts=v["accounts"], balance=v["balance"]) for c, v in sorted(acc.items())]


# ---------------------------------------------------------------------------
# Previsão de caixa
# ---------------------------------------------------------------------------
@router.get("/forecast", response_model=ForecastOut, summary="Previsão de caixa por moeda e período")
def cash_forecast(
    days: int = Query(90, ge=1, le=366), period: Literal["day", "week", "month"] = "week",
    include_orders: bool = Query(False, description="Contar também as encomendas a fornecedor por facturar"),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    return forecast.cash_forecast(db, ctx, days, period, include_orders)


@router.get("/forecast/items", response_model=list[ForecastItemOut], summary="Listar previsões registadas à mão")
def list_forecast_items(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return db.scalars(select(ForecastItem).where(ForecastItem.company_id == ctx.company.id)
                      .order_by(ForecastItem.first_date, ForecastItem.description)).all()


@router.post("/forecast/items", response_model=ForecastItemOut, status_code=status.HTTP_201_CREATED,
             summary="Registar uma entrada ou saída prevista (única ou mensal)")
def create_forecast_item(data: ForecastItemIn, ctx: CompanyContext = Depends(MOV), db: Session = Depends(get_db)):
    return _commit(db, forecast.create_item(db, ctx, data))


@router.delete("/forecast/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Apagar uma previsão")
def delete_forecast_item(item_id: str, ctx: CompanyContext = Depends(MOV), db: Session = Depends(get_db)):
    forecast.delete_item(db, ctx, get_in_company(db, ForecastItem, item_id, ctx.company.id, "Previsão"))
    db.commit()


# ---------------------------------------------------------------------------
# Movimentos
# ---------------------------------------------------------------------------
def _mov(db, ctx, mid) -> TreasuryMovement:
    return get_in_company(db, TreasuryMovement, mid, ctx.company.id, "Movimento")


@router.get("/movements", response_model=Page[MovementOut], summary="Listar movimentos de tesouraria")
def list_movements(
    account_id: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(TreasuryMovement).where(TreasuryMovement.company_id == ctx.company.id)
    if account_id:
        query = query.where(TreasuryMovement.account_id == account_id)
    if status_:
        query = query.where(TreasuryMovement.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(TreasuryMovement.movement_date.desc(), TreasuryMovement.created_at.desc())
                      .offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.get("/movements/{mid}", response_model=MovementOut, summary="Consultar movimento de tesouraria")
def get_movement(mid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _mov(db, ctx, mid)


@router.post("/movements", response_model=MovementOut, status_code=status.HTTP_201_CREATED,
             summary="Registar movimento manual (rascunho)")
def create_movement(data: MovementIn, ctx: CompanyContext = Depends(MOV), db: Session = Depends(get_db)):
    return _commit(db, svc.create_movement(db, ctx, data))


@router.post("/movements/{mid}/confirm", response_model=MovementOut, summary="Confirmar (afecta o saldo)")
def confirm_movement(mid: str, ctx: CompanyContext = Depends(MOV), db: Session = Depends(get_db)):
    return _commit(db, svc.confirm_movement(db, ctx, _mov(db, ctx, mid)))


@router.post("/movements/{mid}/reconcile", response_model=MovementOut, summary="Marcar como reconciliado")
def reconcile_movement(mid: str, ctx: CompanyContext = Depends(MOV), db: Session = Depends(get_db)):
    return _commit(db, svc.reconcile_movement(db, ctx, _mov(db, ctx, mid)))


@router.post("/movements/{mid}/cancel", response_model=MovementOut, summary="Anular movimento de tesouraria")
def cancel_movement(mid: str, data: ReasonIn, ctx: CompanyContext = Depends(MOV), db: Session = Depends(get_db)):
    return _commit(db, svc.cancel_movement(db, ctx, _mov(db, ctx, mid), data.reason))


@router.post("/movements/{mid}/reverse", response_model=MovementOut, status_code=status.HTTP_201_CREATED,
             summary="Estornar movimento confirmado (devolve o movimento inverso)")
def reverse_movement(mid: str, data: ReversalIn, ctx: CompanyContext = Depends(REV), db: Session = Depends(get_db)):
    return _commit(db, svc.reverse_movement(db, ctx, _mov(db, ctx, mid), data.reason, data.reversal_date))


# ---------------------------------------------------------------------------
# Transferências
# ---------------------------------------------------------------------------
def _trf(db, ctx, tid) -> TreasuryTransfer:
    return get_in_company(db, TreasuryTransfer, tid, ctx.company.id, "Transferência")


@router.get("/transfers", response_model=Page[TransferOut], summary="Listar transferências internas")
def list_transfers(
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(TreasuryTransfer).where(TreasuryTransfer.company_id == ctx.company.id)
    if status_:
        query = query.where(TreasuryTransfer.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(TreasuryTransfer.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.get("/transfers/{tid}", response_model=TransferOut, summary="Consultar transferência interna")
def get_transfer(tid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _trf(db, ctx, tid)


@router.post("/transfers", response_model=TransferOut, status_code=status.HTTP_201_CREATED,
             summary="Criar transferência interna")
def create_transfer(data: TransferIn, ctx: CompanyContext = Depends(TRF), db: Session = Depends(get_db)):
    return _commit(db, svc.create_transfer(db, ctx, data))


@router.post("/transfers/{tid}/execute", response_model=TransferOut, summary="Executar (move o dinheiro)")
def execute_transfer(tid: str, ctx: CompanyContext = Depends(TRF), db: Session = Depends(get_db)):
    return _commit(db, svc.execute_transfer(db, ctx, _trf(db, ctx, tid)))


@router.post("/transfers/{tid}/cancel", response_model=TransferOut, summary="Anular transferência interna")
def cancel_transfer(tid: str, data: ReasonIn, ctx: CompanyContext = Depends(TRF), db: Session = Depends(get_db)):
    return _commit(db, svc.cancel_transfer(db, ctx, _trf(db, ctx, tid), data.reason))


@router.post("/transfers/{tid}/reverse", response_model=TransferOut, summary="Estornar transferência executada")
def reverse_transfer(tid: str, data: TransferReversalIn, ctx: CompanyContext = Depends(REV), db: Session = Depends(get_db)):
    return _commit(db, svc.reverse_transfer(db, ctx, _trf(db, ctx, tid), data.reason, data.reversal_date, data.refund_fee))


# ---------------------------------------------------------------------------
# Sessões de caixa
# ---------------------------------------------------------------------------
def _session(db, ctx, sid) -> CashSession:
    return get_in_company(db, CashSession, sid, ctx.company.id, "Sessão de caixa")


def _session_out(db, session: CashSession) -> dict:
    return cash.session_view(db, _commit(db, session))


@router.get("/cash-sessions", response_model=Page[CashSessionOut], summary="Listar sessões de caixa")
def list_cash_sessions(
    account_id: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(CashSession).where(CashSession.company_id == ctx.company.id)
    if account_id:
        query = query.where(CashSession.account_id == account_id)
    if status_:
        query = query.where(CashSession.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(CashSession.opened_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=[cash.session_view(db, s) for s in rows], total=total, page=page, size=size)


@router.get("/cash-sessions/{sid}", response_model=CashSessionOut, summary="Consultar sessão de caixa")
def get_cash_session(sid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return cash.session_view(db, _session(db, ctx, sid))


@router.post("/cash-sessions", response_model=CashSessionOut, status_code=status.HTTP_201_CREATED,
             summary="Abrir caixa com o fundo contado")
def open_cash_session(data: CashSessionIn, ctx: CompanyContext = Depends(CASH), db: Session = Depends(get_db)):
    return _session_out(db, cash.open_session(db, ctx, data))


@router.post("/cash-sessions/{sid}/reinforce", response_model=TransferOut, status_code=status.HTTP_201_CREATED,
             summary="Reforço: traz dinheiro de outra conta para a caixa")
def reinforce_cash(sid: str, data: CashMoveIn, ctx: CompanyContext = Depends(TRF), db: Session = Depends(get_db)):
    return _commit(db, cash.move_cash(db, ctx, _session(db, ctx, sid), data, 1))


@router.post("/cash-sessions/{sid}/withdraw", response_model=TransferOut, status_code=status.HTTP_201_CREATED,
             summary="Sangria: leva dinheiro da caixa para outra conta")
def withdraw_cash(sid: str, data: CashMoveIn, ctx: CompanyContext = Depends(TRF), db: Session = Depends(get_db)):
    return _commit(db, cash.move_cash(db, ctx, _session(db, ctx, sid), data, -1))


@router.post("/cash-sessions/{sid}/count", response_model=CashSessionOut,
             summary="Conferir: regista o dinheiro contado e suspende os movimentos")
def count_cash_session(sid: str, data: CashCountIn, ctx: CompanyContext = Depends(CASH), db: Session = Depends(get_db)):
    return _session_out(db, cash.count_session(db, ctx, _session(db, ctx, sid), data))


@router.post("/cash-sessions/{sid}/resume", response_model=CashSessionOut, summary="Desistir da conferência")
def resume_cash_session(sid: str, ctx: CompanyContext = Depends(CASH), db: Session = Depends(get_db)):
    return _session_out(db, cash.resume_session(db, ctx, _session(db, ctx, sid)))


@router.post("/cash-sessions/{sid}/close", response_model=CashSessionOut,
             summary="Fechar caixa (uma diferença exige justificação)")
def close_cash_session(sid: str, data: ReasonIn, ctx: CompanyContext = Depends(CASH), db: Session = Depends(get_db)):
    return _session_out(db, cash.close_session(db, ctx, _session(db, ctx, sid), data.reason))


# ---------------------------------------------------------------------------
# Extractos e reconciliação bancária
# ---------------------------------------------------------------------------
def _stmt(db, ctx, sid) -> BankStatement:
    return get_in_company(db, BankStatement, sid, ctx.company.id, "Extracto")


def _stmt_out(db, statement: BankStatement) -> dict:
    return reconciliation.statement_view(db, _commit(db, statement))


@router.get("/bank-statements", response_model=Page[StatementSummary], summary="Listar extractos bancários")
def list_bank_statements(
    account_id: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(BankStatement).where(BankStatement.company_id == ctx.company.id)
    if account_id:
        query = query.where(BankStatement.account_id == account_id)
    if status_:
        query = query.where(BankStatement.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(BankStatement.period_end.desc(), BankStatement.created_at.desc())
                      .offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.get("/bank-statements/{sid}", response_model=StatementOut, summary="Consultar extracto e o que falta conferir")
def get_bank_statement(sid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return reconciliation.statement_view(db, _stmt(db, ctx, sid))


@router.post("/bank-statements", response_model=StatementOut, status_code=status.HTTP_201_CREATED,
             summary="Importar extracto (Excel .xlsx, CSV ou OFX)")
def import_bank_statement(
    account_id: str = Form(...),
    file: UploadFile = File(...),
    closing_balance: Decimal | None = Form(None, max_digits=18, decimal_places=2),
    decimal_separator: str | None = Form(None, pattern="^[.,]$"),
    ctx: CompanyContext = Depends(REC), db: Session = Depends(get_db),
):
    content = file.file.read(MAX_STATEMENT_BYTES + 1)
    if len(content) > MAX_STATEMENT_BYTES:
        raise AppError("treasury.statement_size", "O ficheiro excede 5 MB.", 413, "file")
    return _stmt_out(db, reconciliation.import_statement(
        db, ctx, account_id, file.filename or "extracto", content, closing_balance, decimal_separator))


@router.post("/bank-statements/{sid}/auto-match", response_model=StatementOut,
             summary="Conferir automaticamente por referência, valor e data")
def auto_match(sid: str, tolerance_days: int = Query(3, ge=0, le=15),
               ctx: CompanyContext = Depends(REC), db: Session = Depends(get_db)):
    statement = _stmt(db, ctx, sid)
    reconciliation.auto_match(db, ctx, statement, tolerance_days)
    return _stmt_out(db, statement)


@router.post("/bank-statements/{sid}/matches", response_model=StatementOut, status_code=status.HTTP_201_CREATED,
             summary="Conferir à mão (uma ou várias linhas com um ou vários movimentos)")
def create_match(sid: str, data: MatchIn, ctx: CompanyContext = Depends(REC), db: Session = Depends(get_db)):
    statement = _stmt(db, ctx, sid)
    reconciliation.manual_match(db, ctx, statement, data)
    return _stmt_out(db, statement)


@router.delete("/bank-statements/{sid}/matches/{match_id}", response_model=StatementOut, summary="Desfazer correspondência")
def delete_match(sid: str, match_id: str, ctx: CompanyContext = Depends(REC), db: Session = Depends(get_db)):
    return _stmt_out(db, reconciliation.unmatch(db, ctx, _stmt(db, ctx, sid), match_id))


@router.post("/bank-statements/{sid}/lines/{line_id}/movement", response_model=StatementOut,
             status_code=status.HTTP_201_CREATED, summary="Registar comissão, juro ou outro movimento vindo do banco")
def movement_from_line(sid: str, line_id: str, data: BankMovementIn,
                       ctx: CompanyContext = Depends(REC), _: CompanyContext = Depends(MOV), db: Session = Depends(get_db)):
    statement = _stmt(db, ctx, sid)
    reconciliation.movement_from_line(db, ctx, statement, line_id, data)
    return _stmt_out(db, statement)


@router.post("/bank-statements/{sid}/validate", response_model=StatementOut, summary="Validar a reconciliação")
def validate_statement(sid: str, ctx: CompanyContext = Depends(REC), db: Session = Depends(get_db)):
    return _stmt_out(db, reconciliation.validate_statement(db, ctx, _stmt(db, ctx, sid)))


@router.post("/bank-statements/{sid}/close", response_model=StatementOut,
             summary="Encerrar a reconciliação (uma diferença exige justificação)")
def close_statement(sid: str, data: ReasonIn, ctx: CompanyContext = Depends(REC), db: Session = Depends(get_db)):
    return _stmt_out(db, reconciliation.close_statement(db, ctx, _stmt(db, ctx, sid), data.reason))


@router.post("/bank-statements/{sid}/cancel", response_model=StatementOut, summary="Anular a importação")
def cancel_statement(sid: str, data: ReasonIn, ctx: CompanyContext = Depends(REC), db: Session = Depends(get_db)):
    return _stmt_out(db, reconciliation.cancel_statement(db, ctx, _stmt(db, ctx, sid), data.reason))
