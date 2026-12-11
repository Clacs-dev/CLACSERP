from collections import defaultdict
from decimal import Decimal

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.models import TreasuryAccount, TreasuryMovement, TreasuryTransfer
from app.schemas.common import Page
from app.schemas.treasury import (
    AccountIn,
    AccountOut,
    MovementIn,
    MovementOut,
    PositionOut,
    ReasonIn,
    TransferIn,
    TransferOut,
)
from app.services import treasury as svc
from app.services.lookup import get_in_company

router = APIRouter(prefix="/treasury", tags=["Tesouraria"])

READ = require_permission("treasury.read")
ACC = require_permission("treasury.accounts.write")
MOV = require_permission("treasury.movements.write")
TRF = require_permission("treasury.transfers.write")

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
