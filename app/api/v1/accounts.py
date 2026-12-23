from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.database import get_db
from app.core.deps import CompanyContext, get_company_context, require_permission
from app.core.errors import AppError
from app.models import CollectionReminder, Compensation, OpenItem, PaymentPromise, Settlement
from app.schemas.accounts import (
    AccountStatementOut,
    AgingRowOut,
    AllocateIn,
    AllocationOut,
    CompensationIn,
    CompensationOut,
    OpenItemOut,
    PartyBalanceOut,
    PromiseIn,
    PromiseOut,
    ReminderGenerateIn,
    ReminderOut,
    SettlementIn,
    SettlementOut,
)
from app.schemas.common import Page
from app.schemas.treasury import ReasonIn, RejectionIn, ReversalIn
from app.services import accounts as svc
from app.services import compensations, fiscal_print, promises, statements
from app.services.lookup import get_in_company

router = APIRouter(prefix="/accounts", tags=["Contas Correntes"])

READ = require_permission("accounts.read")
RECEIPTS = require_permission("accounts.receipts.write")
PAYMENTS = require_permission("accounts.payments.write")
PAYMENTS_APPROVE = require_permission("accounts.payments.approve")
COLLECTIONS = require_permission("accounts.collections.write")
REVERSE = require_permission("accounts.settlements.reverse")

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
        currency=s.currency, exchange_rate=s.exchange_rate, amount=s.amount, allocated_amount=s.allocated_amount,
        unapplied=ZERO if s.status in ("reversed", "rejected") else s.amount - s.allocated_amount, status=s.status,
        allocations=[AllocationOut.model_validate(a) for a in s.allocations],
        reversal_date=s.reversal_date, reversal_reason=s.reversal_reason, reversed_by=s.reversed_by,
        rejection_reason=s.rejection_reason,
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


@router.get("/statement", response_model=AccountStatementOut, summary="Extracto de conta de um cliente ou fornecedor")
def account_statement(
    party_id: str, kind: Literal["receivable", "payable"] = "receivable",
    date_from: date | None = Query(None, description="Por omissão, 1 de Janeiro do ano final"),
    date_to: date | None = Query(None, description="Por omissão, hoje"),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    return statements.account_statement(db, ctx, kind, party_id, date_from, date_to)


@router.get("/statement.pdf", summary="Extracto de conta em PDF")
def account_statement_pdf(
    party_id: str, kind: Literal["receivable", "payable"] = "receivable",
    date_from: date | None = None, date_to: date | None = None,
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    data = statements.account_statement(db, ctx, kind, party_id, date_from, date_to)
    return Response(content=fiscal_print.build_statement_pdf(ctx.company, data), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="extracto-{data["date_to"]}.pdf"'})


# ---------------------------------------------------------------------------
# Cobranças
# ---------------------------------------------------------------------------
@router.get("/aging", response_model=list[AgingRowOut],
            summary="Mapa de antiguidade de saldos (aging) por parceiro")
def aging(as_of: date | None = None, kind: str = Query("receivable"),
          in_base: bool = Query(False, description="Converter saldos para a moeda base (mapa consolidado multimoeda)"),
          ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return [AgingRowOut(**row) for row in svc.aging(db, ctx, as_of, kind, in_base)]


@router.get("/reminders", response_model=Page[ReminderOut], summary="Listar lembretes de dívida")
def list_reminders(
    status_: str | None = Query(None, alias="status"),
    customer_id: str | None = None,
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(CollectionReminder).where(CollectionReminder.company_id == ctx.company.id)
    if status_:
        query = query.where(CollectionReminder.status == status_)
    if customer_id:
        query = query.where(CollectionReminder.customer_id == customer_id)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(CollectionReminder.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.post("/reminders/generate", response_model=list[ReminderOut], status_code=status.HTTP_201_CREATED,
             summary="Gerar lembretes para clientes com dívida vencida")
def generate_reminders(data: ReminderGenerateIn, ctx: CompanyContext = Depends(COLLECTIONS), db: Session = Depends(get_db)):
    created = svc.generate_reminders(db, ctx, data.as_of, data.min_days, data.channel)
    db.commit()
    for r in created:
        db.refresh(r)
    return created


def _reminder(db, ctx, rid) -> CollectionReminder:
    return get_in_company(db, CollectionReminder, rid, ctx.company.id, "Lembrete")


@router.post("/reminders/{rid}/sent", response_model=ReminderOut, summary="Marcar lembrete como enviado")
def mark_reminder_sent(rid: str, ctx: CompanyContext = Depends(COLLECTIONS), db: Session = Depends(get_db)):
    r = svc.mark_reminder_sent(db, ctx, _reminder(db, ctx, rid))
    db.commit()
    db.refresh(r)
    return r


@router.post("/reminders/{rid}/cancel", response_model=ReminderOut, summary="Anular lembrete")
def cancel_reminder(rid: str, ctx: CompanyContext = Depends(COLLECTIONS), db: Session = Depends(get_db)):
    r = svc.cancel_reminder(db, ctx, _reminder(db, ctx, rid))
    db.commit()
    db.refresh(r)
    return r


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


@router.post("/payments/{sid}/reject", response_model=SettlementOut, summary="Rejeitar um pagamento pendente")
def reject_payment(sid: str, data: RejectionIn, ctx: CompanyContext = Depends(PAYMENTS_APPROVE),
                   db: Session = Depends(get_db)):
    s = svc.reject_payment(db, ctx, get_in_company(db, Settlement, sid, ctx.company.id, "Liquidação"), data.reason)
    db.commit()
    db.refresh(s)
    return _settlement_out(s)


@router.get("/settlements", response_model=Page[SettlementOut], summary="Listar liquidações (recebimentos/pagamentos)")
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


@router.get("/settlements/{sid}", response_model=SettlementOut, summary="Consultar liquidação")
def get_settlement(sid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _settlement_out(get_in_company(db, Settlement, sid, ctx.company.id, "Liquidação"))


@router.post("/settlements/{sid}/allocate", response_model=SettlementOut,
             summary="Aplicar o valor por aplicar (adiantamento) a mais documentos")
def allocate(sid: str, data: AllocateIn, ctx: CompanyContext = Depends(_write_any), db: Session = Depends(get_db)):
    s = svc.allocate(db, ctx, get_in_company(db, Settlement, sid, ctx.company.id, "Liquidação"), data.allocations)
    db.commit()
    db.refresh(s)
    return _settlement_out(s)


@router.post("/settlements/{sid}/reverse", response_model=SettlementOut,
             summary="Estornar recebimento ou pagamento (reabre os documentos e devolve o dinheiro à conta)")
def reverse_settlement(sid: str, data: ReversalIn, ctx: CompanyContext = Depends(REVERSE), db: Session = Depends(get_db)):
    s = svc.reverse_settlement(db, ctx, get_in_company(db, Settlement, sid, ctx.company.id, "Liquidação"),
                               data.reason, data.reversal_date)
    db.commit()
    db.refresh(s)
    return _settlement_out(s)


# ---------------------------------------------------------------------------
# Compensações (nota de crédito ↔ factura)
# ---------------------------------------------------------------------------
@router.get("/compensations", response_model=Page[CompensationOut], summary="Listar compensações")
def list_compensations(
    kind: str | None = None, party_id: str | None = None,
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(Compensation).where(Compensation.company_id == ctx.company.id)
    if kind:
        query = query.where(Compensation.kind == kind)
    if party_id:
        query = query.where(Compensation.party_id == party_id)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(Compensation.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.post("/compensations", response_model=CompensationOut, status_code=status.HTTP_201_CREATED,
             summary="Compensar notas de crédito com facturas do mesmo cliente ou fornecedor")
def create_compensation(data: CompensationIn, ctx: CompanyContext = Depends(_write_any), db: Session = Depends(get_db)):
    needed = "accounts.receipts.write" if data.kind == "receivable" else "accounts.payments.write"
    if not ctx.has(needed):
        raise AppError("auth.forbidden", "Sem permissão para compensar estes documentos.", 403)
    comp = compensations.create(db, ctx, data)
    db.commit()
    db.refresh(comp)
    return comp


@router.get("/compensations/{cid}", response_model=CompensationOut, summary="Consultar compensação")
def get_compensation(cid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return get_in_company(db, Compensation, cid, ctx.company.id, "Compensação")


@router.post("/compensations/{cid}/reverse", response_model=CompensationOut,
             summary="Desfazer uma compensação (os documentos voltam a ficar em aberto)")
def reverse_compensation(cid: str, data: ReversalIn, ctx: CompanyContext = Depends(REVERSE), db: Session = Depends(get_db)):
    comp = compensations.reverse(db, ctx, get_in_company(db, Compensation, cid, ctx.company.id, "Compensação"),
                                 data.reason, data.reversal_date)
    db.commit()
    db.refresh(comp)
    return comp


# ---------------------------------------------------------------------------
# Promessas de pagamento
# ---------------------------------------------------------------------------
@router.get("/promises", response_model=Page[PromiseOut], summary="Listar promessas de pagamento")
def list_promises(
    customer_id: str | None = None, open_item_id: str | None = None,
    status_: Literal["pending", "kept", "broken", "cancelled"] | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    rows = [r for r in promises.states(db, ctx.company.id, customer_id, open_item_id)
            if status_ is None or r["status"] == status_]
    return Page(items=[promises.out(r) for r in rows[(page - 1) * size:page * size]], total=len(rows), page=page, size=size)


@router.post("/promises", response_model=PromiseOut, status_code=status.HTTP_201_CREATED,
             summary="Registar a promessa de pagamento de um cliente sobre uma factura")
def create_promise(data: PromiseIn, ctx: CompanyContext = Depends(COLLECTIONS), db: Session = Depends(get_db)):
    promise = promises.create(db, ctx, data)
    db.commit()
    return promises.one(db, promise)


@router.post("/promises/{pid}/cancel", response_model=PromiseOut, summary="Anular uma promessa de pagamento")
def cancel_promise(pid: str, data: ReasonIn, ctx: CompanyContext = Depends(COLLECTIONS), db: Session = Depends(get_db)):
    promise = promises.cancel(db, ctx, get_in_company(db, PaymentPromise, pid, ctx.company.id, "Promessa"), data.reason)
    db.commit()
    return promises.one(db, promise)
