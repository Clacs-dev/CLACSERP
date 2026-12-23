from datetime import date

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.core.errors import AppError
from app.models import (
    GoodsReceipt,
    PurchaseInvoice,
    PurchaseOrder,
    PurchaseReturn,
    Quotation,
    QuotationRequest,
    Requisition,
    Supplier,
    SupplierBankAccount,
    SupplierContact,
    SupplierEvaluation,
)
from app.schemas.common import Page
from app.schemas.purchasing import (
    BankAccountIn,
    BankAccountOut,
    ContactIn,
    ContactOut,
    DecisionIn,
    EvaluationIn,
    EvaluationOut,
    InvoiceIn,
    InvoiceOut,
    OrderIn,
    OrderOut,
    QuotationComparisonOut,
    QuotationDeclineIn,
    QuotationEmailIn,
    QuotationIn,
    QuotationInviteIn,
    QuotationOrderIn,
    QuotationOut,
    QuotationRequestIn,
    QuotationRequestOut,
    QuotationScoresIn,
    QuotationUpdate,
    ReasonIn,
    ReceiptIn,
    ReceiptOut,
    ReplenishmentRequisitionIn,
    RequisitionIn,
    RequisitionOut,
    ReturnIn,
    ReturnOut,
    SupplierIn,
    SupplierOut,
    SupplierPerformanceOut,
)
from app.services import purchasing as svc
from app.services import fiscal_print, replenishment
from app.services import quotations as quo
from app.services import suppliers as sup_svc
from app.services.lookup import get_in_company

router = APIRouter(prefix="/purchasing", tags=["Compras"])

READ = require_permission("purchasing.read")
SUP = require_permission("purchasing.suppliers.write")
BANK = require_permission("purchasing.suppliers.bank")
REQW = require_permission("purchasing.requisitions.write")
QUO = require_permission("purchasing.quotations.write")
ORD = require_permission("purchasing.orders.write")
RCP = require_permission("purchasing.receipts.write")
INV = require_permission("purchasing.invoices.write")
RET = require_permission("purchasing.returns.write")


def _commit(db: Session, obj):
    db.commit()
    db.refresh(obj)
    return obj


# ---------------------------------------------------------------------------
# Fornecedores
# ---------------------------------------------------------------------------
@router.get("/suppliers", response_model=Page[SupplierOut], summary="Listar fornecedores")
def list_suppliers(
    q: str | None = Query(None, description="Código, nome ou NIF"),
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ),
    db: Session = Depends(get_db),
):
    query = select(Supplier).where(Supplier.company_id == ctx.company.id)
    if status_:
        query = query.where(Supplier.status == status_)
    if q:
        like = f"%{q}%"
        query = query.where(or_(Supplier.code.ilike(like), Supplier.legal_name.ilike(like), Supplier.nif.ilike(like)))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(Supplier.legal_name).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.post("/suppliers", response_model=SupplierOut, status_code=status.HTTP_201_CREATED,
             summary="Criar fornecedor")
def create_supplier(data: SupplierIn, ctx: CompanyContext = Depends(SUP), db: Session = Depends(get_db)):
    return _commit(db, svc.create_supplier(db, ctx, data))


@router.get("/suppliers/{supplier_id}", response_model=SupplierOut, summary="Consultar fornecedor")
def get_supplier(supplier_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return get_in_company(db, Supplier, supplier_id, ctx.company.id, "Fornecedor")


@router.patch("/suppliers/{supplier_id}", response_model=SupplierOut, summary="Editar fornecedor")
def update_supplier(supplier_id: str, data: SupplierIn, ctx: CompanyContext = Depends(SUP), db: Session = Depends(get_db)):
    supplier = get_in_company(db, Supplier, supplier_id, ctx.company.id, "Fornecedor")
    return _commit(db, svc.update_supplier(db, ctx, supplier, data))


def _sup(db, ctx, supplier_id) -> Supplier:
    return get_in_company(db, Supplier, supplier_id, ctx.company.id, "Fornecedor")


def _sup_record(db, ctx, model, supplier_id, record_id, label):
    record = get_in_company(db, model, record_id, ctx.company.id, label)
    if record.supplier_id != supplier_id:
        raise AppError(f"{model.__tablename__}.not_found", f"{label} não encontrado(a).", 404)
    return record


@router.get("/suppliers/{supplier_id}/contacts", response_model=list[ContactOut], summary="Listar contactos do fornecedor")
def list_contacts(supplier_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return sup_svc.records_of(db, SupplierContact, _sup(db, ctx, supplier_id))


@router.post("/suppliers/{supplier_id}/contacts", response_model=ContactOut, status_code=status.HTTP_201_CREATED,
             summary="Acrescentar contacto")
def create_contact(supplier_id: str, data: ContactIn, ctx: CompanyContext = Depends(SUP), db: Session = Depends(get_db)):
    return _commit(db, sup_svc.save_contact(db, ctx, _sup(db, ctx, supplier_id), None, data))


@router.put("/suppliers/{supplier_id}/contacts/{cid}", response_model=ContactOut, summary="Editar contacto")
def update_contact(supplier_id: str, cid: str, data: ContactIn, ctx: CompanyContext = Depends(SUP), db: Session = Depends(get_db)):
    contact = _sup_record(db, ctx, SupplierContact, supplier_id, cid, "Contacto")
    return _commit(db, sup_svc.save_contact(db, ctx, _sup(db, ctx, supplier_id), contact, data))


@router.delete("/suppliers/{supplier_id}/contacts/{cid}", status_code=status.HTTP_204_NO_CONTENT, summary="Apagar contacto")
def delete_contact(supplier_id: str, cid: str, ctx: CompanyContext = Depends(SUP), db: Session = Depends(get_db)):
    contact = _sup_record(db, ctx, SupplierContact, supplier_id, cid, "Contacto")
    sup_svc.remove(db, ctx, "supplier_contact", _sup(db, ctx, supplier_id), contact)
    db.commit()


@router.get("/suppliers/{supplier_id}/bank-accounts", response_model=list[BankAccountOut],
            summary="Listar contas bancárias do fornecedor")
def list_bank_accounts(supplier_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return sup_svc.records_of(db, SupplierBankAccount, _sup(db, ctx, supplier_id))


@router.post("/suppliers/{supplier_id}/bank-accounts", response_model=BankAccountOut, status_code=status.HTTP_201_CREATED,
             summary="Acrescentar conta bancária (valida o IBAN)")
def create_bank_account(supplier_id: str, data: BankAccountIn, ctx: CompanyContext = Depends(BANK), db: Session = Depends(get_db)):
    return _commit(db, sup_svc.save_bank_account(db, ctx, _sup(db, ctx, supplier_id), None, data))


@router.put("/suppliers/{supplier_id}/bank-accounts/{bid}", response_model=BankAccountOut, summary="Editar conta bancária")
def update_bank_account(supplier_id: str, bid: str, data: BankAccountIn, ctx: CompanyContext = Depends(BANK),
                        db: Session = Depends(get_db)):
    account = _sup_record(db, ctx, SupplierBankAccount, supplier_id, bid, "Conta bancária")
    return _commit(db, sup_svc.save_bank_account(db, ctx, _sup(db, ctx, supplier_id), account, data))


@router.delete("/suppliers/{supplier_id}/bank-accounts/{bid}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Apagar conta bancária")
def delete_bank_account(supplier_id: str, bid: str, ctx: CompanyContext = Depends(BANK), db: Session = Depends(get_db)):
    account = _sup_record(db, ctx, SupplierBankAccount, supplier_id, bid, "Conta bancária")
    sup_svc.remove(db, ctx, "supplier_bank_account", _sup(db, ctx, supplier_id), account)
    db.commit()


@router.get("/suppliers/{supplier_id}/performance", response_model=SupplierPerformanceOut,
            summary="Desempenho do fornecedor: prazos, devoluções e respostas a cotações")
def supplier_performance(supplier_id: str, date_from: date | None = None, date_to: date | None = None,
                         ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return sup_svc.performance(db, ctx, _sup(db, ctx, supplier_id), date_from, date_to)


@router.get("/suppliers/{supplier_id}/evaluations", response_model=list[EvaluationOut], summary="Listar avaliações do fornecedor")
def list_evaluations(supplier_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return sup_svc.records_of(db, SupplierEvaluation, _sup(db, ctx, supplier_id))


@router.post("/suppliers/{supplier_id}/evaluations", response_model=EvaluationOut, status_code=status.HTTP_201_CREATED,
             summary="Avaliar o fornecedor num período")
def create_evaluation(supplier_id: str, data: EvaluationIn, ctx: CompanyContext = Depends(SUP), db: Session = Depends(get_db)):
    return _commit(db, sup_svc.evaluate(db, ctx, _sup(db, ctx, supplier_id), data))


# ---------------------------------------------------------------------------
# Requisições
# ---------------------------------------------------------------------------
def _req(db, ctx, rid) -> Requisition:
    return get_in_company(db, Requisition, rid, ctx.company.id, "Requisição")


@router.get("/requisitions", response_model=Page[RequisitionOut], summary="Listar requisições")
def list_requisitions(
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(Requisition).where(Requisition.company_id == ctx.company.id)
    if status_:
        query = query.where(Requisition.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(Requisition.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.post("/requisitions", response_model=RequisitionOut, status_code=status.HTTP_201_CREATED,
             summary="Criar requisição interna")
def create_requisition(data: RequisitionIn, ctx: CompanyContext = Depends(REQW), db: Session = Depends(get_db)):
    return _commit(db, svc.create_requisition(db, ctx, data))


@router.post("/requisitions/replenishment", response_model=RequisitionOut, status_code=status.HTTP_201_CREATED,
             summary="Criar requisição (rascunho) com o que falta para repor o stock mínimo")
def create_replenishment_requisition(data: ReplenishmentRequisitionIn, ctx: CompanyContext = Depends(REQW),
                                     db: Session = Depends(get_db)):
    return _commit(db, replenishment.create_requisition(db, ctx, data))


@router.get("/requisitions/{rid}", response_model=RequisitionOut, summary="Consultar requisição")
def get_requisition(rid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _req(db, ctx, rid)


@router.post("/requisitions/{rid}/submit", response_model=RequisitionOut, summary="Submeter requisição para aprovação")
def submit_requisition(rid: str, ctx: CompanyContext = Depends(REQW), db: Session = Depends(get_db)):
    return _commit(db, svc.submit_requisition(db, ctx, _req(db, ctx, rid)))


@router.post("/requisitions/{rid}/decision", response_model=RequisitionOut, summary="Aprovar ou rejeitar requisição")
def decide_requisition(rid: str, data: DecisionIn, ctx: CompanyContext = Depends(REQW), db: Session = Depends(get_db)):
    return _commit(db, svc.decide_requisition(db, ctx, _req(db, ctx, rid), data.decision == "approved", data.reason))


# ---------------------------------------------------------------------------
# Pedidos de cotação e propostas
# ---------------------------------------------------------------------------
def _rfq(db, ctx, qid) -> QuotationRequest:
    return get_in_company(db, QuotationRequest, qid, ctx.company.id, "Pedido de cotação")


def _quotation(db, ctx, qid) -> Quotation:
    return get_in_company(db, Quotation, qid, ctx.company.id, "Proposta")


@router.get("/quotation-requests", response_model=Page[QuotationRequestOut], summary="Listar pedidos de cotação")
def list_quotation_requests(
    requisition_id: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(QuotationRequest).where(QuotationRequest.company_id == ctx.company.id)
    if requisition_id:
        query = query.where(QuotationRequest.requisition_id == requisition_id)
    if status_:
        query = query.where(QuotationRequest.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(QuotationRequest.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.post("/quotation-requests", response_model=QuotationRequestOut, status_code=status.HTTP_201_CREATED,
             summary="Criar pedido de cotação (linhas vazias = as da requisição)")
def create_quotation_request(data: QuotationRequestIn, ctx: CompanyContext = Depends(QUO), db: Session = Depends(get_db)):
    return _commit(db, quo.create_request(db, ctx, data))


@router.get("/quotation-requests/{qid}", response_model=QuotationRequestOut, summary="Consultar pedido de cotação")
def get_quotation_request(qid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _rfq(db, ctx, qid)


@router.post("/quotation-requests/{qid}/send", response_model=QuotationRequestOut,
             summary="Numerar o pedido e abri-lo a propostas (idempotente)")
def send_quotation_request(qid: str, ctx: CompanyContext = Depends(QUO), db: Session = Depends(get_db)):
    return _commit(db, quo.send_request(db, ctx, _rfq(db, ctx, qid)))


@router.get("/quotation-requests/{qid}/pdf", summary="Pedido de cotação em PDF (sem os outros convidados)")
def quotation_request_pdf(qid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    pdf = fiscal_print.build_quotation_request_pdf(ctx.company, _rfq(db, ctx, qid))
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": 'inline; filename="pedido-cotacao.pdf"'})


@router.post("/quotation-requests/{qid}/email", response_model=QuotationRequestOut,
             summary="Enviar o pedido por email aos fornecedores convidados")
def email_quotation_request(qid: str, data: QuotationEmailIn, ctx: CompanyContext = Depends(QUO), db: Session = Depends(get_db)):
    return _commit(db, quo.email_request(db, ctx, _rfq(db, ctx, qid), data.supplier_ids))


@router.post("/quotation-requests/{qid}/suppliers", response_model=QuotationRequestOut, summary="Convidar mais um fornecedor")
def invite_quotation_supplier(qid: str, data: QuotationInviteIn, ctx: CompanyContext = Depends(QUO), db: Session = Depends(get_db)):
    return _commit(db, quo.invite_supplier(db, ctx, _rfq(db, ctx, qid), data.supplier_id))


@router.post("/quotation-requests/{qid}/decline", response_model=QuotationRequestOut,
             summary="Registar que um fornecedor não vai apresentar proposta")
def decline_quotation(qid: str, data: QuotationDeclineIn, ctx: CompanyContext = Depends(QUO), db: Session = Depends(get_db)):
    return _commit(db, quo.decline(db, ctx, _rfq(db, ctx, qid), data.supplier_id, data.reason))


@router.get("/quotation-requests/{qid}/quotations", response_model=list[QuotationOut], summary="Listar propostas recebidas")
def list_quotations(qid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return quo.quotations_of(db, _rfq(db, ctx, qid))


@router.post("/quotation-requests/{qid}/quotations", response_model=QuotationOut, status_code=status.HTTP_201_CREATED,
             summary="Registar a proposta de um fornecedor convidado")
def create_quotation(qid: str, data: QuotationIn, ctx: CompanyContext = Depends(QUO), db: Session = Depends(get_db)):
    return _commit(db, quo.create_quotation(db, ctx, _rfq(db, ctx, qid), data))


@router.get("/quotation-requests/{qid}/comparison", response_model=QuotationComparisonOut,
            summary="Comparação ponderada das propostas, com recomendação")
def compare_quotations(qid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return quo.compare(db, _rfq(db, ctx, qid))


@router.post("/quotation-requests/{qid}/order", response_model=OrderOut, status_code=status.HTTP_201_CREATED,
             summary="Criar a encomenda a partir da proposta seleccionada")
def order_from_quotation(qid: str, data: QuotationOrderIn, ctx: CompanyContext = Depends(ORD), db: Session = Depends(get_db)):
    return _commit(db, quo.create_order(db, ctx, _rfq(db, ctx, qid), data))


@router.post("/quotation-requests/{qid}/close", response_model=QuotationRequestOut, summary="Encerrar o pedido sem adjudicar")
def close_quotation_request(qid: str, data: ReasonIn, ctx: CompanyContext = Depends(QUO), db: Session = Depends(get_db)):
    return _commit(db, quo.close_request(db, ctx, _rfq(db, ctx, qid), data.reason, cancel=False))


@router.post("/quotation-requests/{qid}/cancel", response_model=QuotationRequestOut, summary="Anular o pedido de cotação")
def cancel_quotation_request(qid: str, data: ReasonIn, ctx: CompanyContext = Depends(QUO), db: Session = Depends(get_db)):
    return _commit(db, quo.close_request(db, ctx, _rfq(db, ctx, qid), data.reason, cancel=True))


@router.put("/quotations/{qid}", response_model=QuotationOut, summary="Rever uma proposta (até à selecção)")
def update_quotation(qid: str, data: QuotationUpdate, ctx: CompanyContext = Depends(QUO), db: Session = Depends(get_db)):
    return _commit(db, quo.update_quotation(db, ctx, _quotation(db, ctx, qid), data))


@router.post("/quotations/{qid}/scores", response_model=QuotationOut,
             summary="Pontuar qualidade, conformidade e histórico (0-100)")
def score_quotation(qid: str, data: QuotationScoresIn, ctx: CompanyContext = Depends(QUO), db: Session = Depends(get_db)):
    return _commit(db, quo.score_quotation(db, ctx, _quotation(db, ctx, qid), data))


@router.post("/quotations/{qid}/select", response_model=QuotationOut,
             summary="Seleccionar a proposta (justificação obrigatória se não for a recomendada)")
def select_quotation(qid: str, data: ReasonIn, ctx: CompanyContext = Depends(QUO), db: Session = Depends(get_db)):
    return _commit(db, quo.select_quotation(db, ctx, _quotation(db, ctx, qid), data.reason))


# ---------------------------------------------------------------------------
# Encomendas
# ---------------------------------------------------------------------------
def _order(db, ctx, oid) -> PurchaseOrder:
    return get_in_company(db, PurchaseOrder, oid, ctx.company.id, "Encomenda")


@router.get("/orders", response_model=Page[OrderOut], summary="Listar encomendas a fornecedor")
def list_orders(
    supplier_id: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(PurchaseOrder).where(PurchaseOrder.company_id == ctx.company.id)
    if supplier_id:
        query = query.where(PurchaseOrder.supplier_id == supplier_id)
    if status_:
        query = query.where(PurchaseOrder.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(PurchaseOrder.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.post("/orders", response_model=OrderOut, status_code=status.HTTP_201_CREATED,
             summary="Criar encomenda a fornecedor")
def create_order(data: OrderIn, ctx: CompanyContext = Depends(ORD), db: Session = Depends(get_db)):
    return _commit(db, svc.create_order(db, ctx, data))


@router.get("/orders/{oid}", response_model=OrderOut, summary="Consultar encomenda")
def get_order(oid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _order(db, ctx, oid)


@router.post("/orders/{oid}/issue", response_model=OrderOut, summary="Emitir/aprovar a encomenda (idempotente)")
def issue_order(oid: str, ctx: CompanyContext = Depends(ORD), db: Session = Depends(get_db)):
    return _commit(db, svc.issue_order(db, ctx, _order(db, ctx, oid)))


@router.post("/orders/{oid}/cancel", response_model=OrderOut, summary="Anular encomenda")
def cancel_order(oid: str, data: ReasonIn, ctx: CompanyContext = Depends(ORD), db: Session = Depends(get_db)):
    return _commit(db, svc.cancel_order(db, ctx, _order(db, ctx, oid), data.reason))


@router.post("/orders/{oid}/receipts", response_model=ReceiptOut, status_code=status.HTTP_201_CREATED,
             summary="Criar recepção da encomenda (rascunho; linhas vazias = tudo o que falta)")
def create_receipt(oid: str, data: ReceiptIn, ctx: CompanyContext = Depends(RCP), db: Session = Depends(get_db)):
    return _commit(db, svc.create_receipt(db, ctx, _order(db, ctx, oid), data))


# ---------------------------------------------------------------------------
# Recepções
# ---------------------------------------------------------------------------
def _receipt(db, ctx, rid) -> GoodsReceipt:
    return get_in_company(db, GoodsReceipt, rid, ctx.company.id, "Recepção")


@router.get("/receipts", response_model=Page[ReceiptOut], summary="Listar recepções de mercadoria")
def list_receipts(
    order_id: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(GoodsReceipt).where(GoodsReceipt.company_id == ctx.company.id)
    if order_id:
        query = query.where(GoodsReceipt.order_id == order_id)
    if status_:
        query = query.where(GoodsReceipt.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(GoodsReceipt.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.get("/receipts/{rid}", response_model=ReceiptOut, summary="Consultar recepção")
def get_receipt(rid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _receipt(db, ctx, rid)


@router.post("/receipts/{rid}/confirm", response_model=ReceiptOut, summary="Confirmar recepção (dá entrada no stock)")
def confirm_receipt(rid: str, ctx: CompanyContext = Depends(RCP), db: Session = Depends(get_db)):
    return _commit(db, svc.confirm_receipt(db, ctx, _receipt(db, ctx, rid)))


@router.post("/receipts/{rid}/cancel", response_model=ReceiptOut, summary="Anular recepção")
def cancel_receipt(rid: str, data: ReasonIn, ctx: CompanyContext = Depends(RCP), db: Session = Depends(get_db)):
    return _commit(db, svc.cancel_receipt(db, ctx, _receipt(db, ctx, rid), data.reason))


# ---------------------------------------------------------------------------
# Facturas de fornecedor
# ---------------------------------------------------------------------------
def _invoice(db, ctx, iid) -> PurchaseInvoice:
    return get_in_company(db, PurchaseInvoice, iid, ctx.company.id, "Factura")


@router.get("/invoices", response_model=Page[InvoiceOut], summary="Listar facturas de fornecedor")
def list_invoices(
    supplier_id: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(PurchaseInvoice).where(PurchaseInvoice.company_id == ctx.company.id)
    if supplier_id:
        query = query.where(PurchaseInvoice.supplier_id == supplier_id)
    if status_:
        query = query.where(PurchaseInvoice.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(PurchaseInvoice.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.post("/invoices", response_model=InvoiceOut, status_code=status.HTTP_201_CREATED,
             summary="Registar factura de fornecedor (bloqueia duplicados por fornecedor/número)")
def create_invoice(data: InvoiceIn, ctx: CompanyContext = Depends(INV), db: Session = Depends(get_db)):
    return _commit(db, svc.create_invoice(db, ctx, data))


@router.get("/invoices/{iid}", response_model=InvoiceOut, summary="Consultar factura de fornecedor")
def get_invoice(iid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _invoice(db, ctx, iid)


@router.post("/invoices/{iid}/validate", response_model=InvoiceOut,
             summary="Validar factura (cria obrigação em Contas Correntes via evento)")
def validate_invoice(iid: str, ctx: CompanyContext = Depends(INV), db: Session = Depends(get_db)):
    return _commit(db, svc.validate_invoice(db, ctx, _invoice(db, ctx, iid)))


@router.post("/invoices/{iid}/cancel", response_model=InvoiceOut, summary="Anular factura de fornecedor")
def cancel_invoice(iid: str, data: ReasonIn, ctx: CompanyContext = Depends(INV), db: Session = Depends(get_db)):
    return _commit(db, svc.cancel_invoice(db, ctx, _invoice(db, ctx, iid), data.reason))


# ---------------------------------------------------------------------------
# Devoluções a fornecedor
# ---------------------------------------------------------------------------
def _return(db, ctx, rid) -> PurchaseReturn:
    return get_in_company(db, PurchaseReturn, rid, ctx.company.id, "Devolução")


@router.get("/returns", response_model=Page[ReturnOut], summary="Listar devoluções a fornecedor")
def list_returns(
    supplier_id: str | None = None,
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(PurchaseReturn).where(PurchaseReturn.company_id == ctx.company.id)
    if supplier_id:
        query = query.where(PurchaseReturn.supplier_id == supplier_id)
    if status_:
        query = query.where(PurchaseReturn.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(PurchaseReturn.created_at.desc()).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.post("/returns", response_model=ReturnOut, status_code=status.HTTP_201_CREATED,
             summary="Registar devolução a fornecedor (rascunho)")
def create_return(data: ReturnIn, ctx: CompanyContext = Depends(RET), db: Session = Depends(get_db)):
    return _commit(db, svc.create_return(db, ctx, data))


@router.get("/returns/{rid}", response_model=ReturnOut, summary="Consultar devolução")
def get_return(rid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _return(db, ctx, rid)


@router.post("/returns/{rid}/confirm", response_model=ReturnOut,
             summary="Confirmar devolução (sai do stock e reduz a dívida ao fornecedor)")
def confirm_return(rid: str, ctx: CompanyContext = Depends(RET), db: Session = Depends(get_db)):
    return _commit(db, svc.confirm_return(db, ctx, _return(db, ctx, rid)))


@router.post("/returns/{rid}/cancel", response_model=ReturnOut, summary="Anular devolução")
def cancel_return(rid: str, data: ReasonIn, ctx: CompanyContext = Depends(RET), db: Session = Depends(get_db)):
    return _commit(db, svc.cancel_return(db, ctx, _return(db, ctx, rid), data.reason))
