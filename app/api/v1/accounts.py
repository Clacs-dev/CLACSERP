from collections import defaultdict
from decimal import Decimal

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.database import get_db
from app.core.deps import CompanyContext, get_company_context, require_permission
from app.core.errors import AppError
from app.models import OpenItem, Settlement
from app.schemas.accounts import (
    AllocateIn,
    AllocationOut,
    OpenItemOut,
    PartyBalanceOut,
    SettlementIn,
    SettlementOut,
)
from app.schemas.common import Page
from app.services import accounts as svc
from app.services.lookup import get_in_company

router = APIRouter(prefix="/accounts", tags=["Contas Correntes"])

READ = require_permission("accounts.read")
RECEIPTS = require_permission("accounts.receipts.write")
PAYMENTS = require_permission("accounts.payments.write")
PAYMENTS_APPROVE = require_permission("accounts.payments.approve")

ZERO = Decimal(0)


def _write_any(ctx: CompanyContext = Depends(get_company_context)) -> CompanyContext:
    if not (ctx.has("accounts.receipts.write") or ctx.has("accounts.payments.write")):
        raise AppError("auth.forbidden", "Sem permissão para alocar liquidações.", 403)
    return ctx


def _item_out(i: OpenItem) -> OpenItemOut:
    balance = i.original_amount - i.settled_amount
    return OpenItemOut(
        id=i.id, kind=i.kind, party_type=i.party_type, party_id=i.party_id, party_name=i.party_name,
        source_doc_type=i.source_doc_type, source_doc_number=i.source_doc_number, issue_date=i.issue_date,
        due_date=i.due_date, currency=i.currency, original_amount=i.original_amount, settled_amount=i.settled_amount,
        balance=balance, status=i.status, overdue=bool(i.due_date and i.due_date < today() and balance > 0),
    )


def _settlement_out(s: Settlement) -> SettlementOut:
    return SettlementOut(
        id=s.id, number=s.number, doc_number=s.doc_number, kind=s.kind, party_type=s.party_type, party_id=s.party_id,
        party_name=s.party_name, settlement_date=s.settlement_date, method=s.method, reference=s.reference,
        currency=s.currency, amount=s.amount, allocated_amount=s.allocated_amount,
        unapplied=s.amount - s.allocated_amount, status=s.status,
        allocations=[AllocationOut.model_validate(a) for a in s.allocations],
    )


# ---------------------------------------------------------------------------
# Documentos em aberto e saldos
# ---------------------------------------------------------------------------
@router.post("/sync", summary="Materializa documentos em aberto de facturas emitidas antes deste módulo")
def sync(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    processed = svc.process_pending(db, ctx)
    db.commit()
    return {"processed": processed}


@router.get("/open-items", response_model=Page[OpenItemOut], summary="Documentos em aberto (open items)")
def list_open_items(
    kind: str | None = Query(None, description="receivable | payable"),
    party_id: str | None = None,
    only_open: bool = Query(True, description="Apenas com saldo por liquidar"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(OpenItem).where(OpenItem.company_id == ctx.company.id)
    if kind:
        query = query.where(OpenItem.kind == kind)
    if party_id:
        query = query.where(OpenItem.party_id == party_id)
    if only_open:
        query = query.where(OpenItem.status != "settled")
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(OpenItem.due_date, OpenItem.issue_date).offset((page - 1) * size).limit(size)).all()
    return Page(items=[_item_out(i) for i in rows], total=total, page=page, size=size)


@router.get("/balances", response_model=list[PartyBalanceOut],
            summary="Saldo por parceiro (receivable = clientes, payable = fornecedores)")
def balances(kind: str = Query("receivable"), ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    rows = db.scalars(select(OpenItem).where(OpenItem.company_id == ctx.company.id, OpenItem.kind == kind)).all()
    acc: dict[str, dict] = defaultdict(lambda: {"name": None, "count": 0, "balance": ZERO, "overdue": ZERO})
    for i in rows:
        bal = i.original_amount - i.settled_amount
        a = acc[i.party_id]
        a["name"] = i.party_name
        if bal != 0:
            a["count"] += 1
            a["balance"] += bal
            if i.due_date and i.due_date < today() and bal > 0:
                a["overdue"] += bal
    out = [PartyBalanceOut(party_id=pid, party_name=v["name"], open_count=v["count"], balance=v["balance"], overdue=v["overdue"])
           for pid, v in acc.items() if v["count"]]
    out.sort(key=lambda p: p.balance, reverse=True)
    return out


# ---------------------------------------------------------------------------
# Recebimentos / pagamentos (liquidações)
# ---------------------------------------------------------------------------
@router.post("/receipts", response_model=SettlementOut, status_code=status.HTTP_201_CREATED,
             summary="Recebimento de cliente, alocado a documentos em aberto")
def create_receipt(data: SettlementIn, ctx: CompanyContext = Depends(RECEIPTS), db: Session = Depends(get_db)):
    s = svc.create_settlement(db, ctx, "receipt", data)
    db.commit()
    db.refresh(s)
    return _settlement_out(s)


@router.post("/payments", response_model=SettlementOut, status_code=status.HTTP_201_CREATED,
             summary="Pagamento a fornecedor, alocado a documentos em aberto")
def create_payment(data: SettlementIn, ctx: CompanyContext = Depends(PAYMENTS), db: Session = Depends(get_db)):
    s = svc.create_settlement(db, ctx, "payment", data)
    db.commit()
    db.refresh(s)
    return _settlement_out(s)


@router.post("/payments/{sid}/approve", response_model=SettlementOut,
             summary="Aprovar e executar um pagamento pendente (quem registou não pode aprovar)")
def approve_payment(sid: str, ctx: CompanyContext = Depends(PAYMENTS_APPROVE), db: Session = Depends(get_db)):
    s = svc.approve_payment(db, ctx, get_in_company(db, Settlement, sid, ctx.company.id, "Liquidação"))
    db.commit()
    db.refresh(s)
    return _settlement_out(s)


@router.get("/settlements", response_model=Page[SettlementOut])
def list_settlements(
    kind: str | None = None,
    party_id: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(Settlement).where(Settlement.company_id == ctx.company.id)
    if kind:
        query = query.where(Settlement.kind == kind)
    if status_:
        query = query.where(Settlement.status == status_)
    if party_id:
        query = query.where(Settlement.party_id == party_id)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(Settlement.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=[_settlement_out(s) for s in rows], total=total, page=page, size=size)


@router.get("/settlements/{sid}", response_model=SettlementOut)
def get_settlement(sid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _settlement_out(get_in_company(db, Settlement, sid, ctx.company.id, "Liquidação"))


@router.post("/settlements/{sid}/allocate", response_model=SettlementOut,
             summary="Aplicar o valor por aplicar (adiantamento) a mais documentos")
def allocate(sid: str, data: AllocateIn, ctx: CompanyContext = Depends(_write_any), db: Session = Depends(get_db)):
    s = svc.allocate(db, ctx, get_in_company(db, Settlement, sid, ctx.company.id, "Liquidação"), data.allocations)
    db.commit()
    db.refresh(s)
    return _settlement_out(s)
