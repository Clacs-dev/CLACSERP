from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.core.catalog import SALES_DOC_TYPES
from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.core.errors import AppError
from app.models import Company, CostCenter, CustomerReturn, Customer, Item, Project, Salesperson, SalesDocument
from app.schemas.common import Page
from app.schemas.sales import (
    ConvertIn,
    CreditReturnIn,
    CustomerReturnIn,
    CustomerReturnOut,
    InspectIn,
    ProposalDecisionIn,
    ReasonIn,
    ReportRow,
    SalesDocumentIn,
    SalesDocumentOut,
    SalesDocumentSummaryOut,
    SalesReportOut,
)
from app.services import saft
from app.services import sales_print
from app.services import sales as svc
from app.services import sales_returns as svc_ret
from app.services.lookup import get_in_company

router = APIRouter(prefix="/sales", tags=["Vendas"])

READ = require_permission("sales.documents.read")
WRITE = require_permission("sales.documents.write")
ISSUE = require_permission("sales.documents.issue")
APPROVE = require_permission("sales.documents.approve")
CANCEL = require_permission("sales.documents.cancel")


def _doc(db: Session, ctx: CompanyContext, doc_id: str) -> SalesDocument:
    return get_in_company(db, SalesDocument, doc_id, ctx.company.id, "Documento")


def _out(db: Session, doc: SalesDocument) -> SalesDocumentOut:
    db.commit()
    db.refresh(doc)
    return SalesDocumentOut.build(doc)


@router.get("/document-types", summary="Tipos de documento de venda e conversões permitidas")
def document_types(_: CompanyContext = Depends(READ)):
    return {k: {"name": v.name, "fiscal": v.fiscal, "targets": list(v.targets)} for k, v in SALES_DOC_TYPES.items()}


@router.get("/saft", summary="Exportar SAF-T (AO) de facturação (XML)")
def export_saft(
    year: int = Query(..., ge=2000, le=9999, description="Exercício fiscal"),
    month: int | None = Query(None, ge=1, le=12, description="Mês (omisso = ano inteiro)"),
    accounting: bool = Query(True, description="Incluir contabilidade (base I); False = só facturação (base F)"),
    ctx: CompanyContext = Depends(require_permission("sales.reports.read")),
    db: Session = Depends(get_db),
):
    company = db.get(Company, ctx.company.id)
    xml = saft.build_saft(db, company, year, month, accounting=accounting)
    suffix = f"{year}{month:02d}" if month else str(year)
    filename = f"SAFT_AO_{company.nif or company.code}_{suffix}.xml"
    return Response(
        content=xml,
        media_type="application/xml",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/documents/{doc_id}/pdf", summary="Imprimir documento de venda (PDF legal com QR)")
def document_pdf(doc_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    doc = _doc(db, ctx, doc_id)
    company = db.get(Company, ctx.company.id)
    source = (
        db.get(SalesDocument, doc.source_document_id)
        if doc.doc_type in ("NC", "ND") and doc.source_document_id
        else None
    )
    reprint = False
    # Conta impressões dos documentos equivalentes emitidos: da 2.ª em diante é
    # reimpressão e leva a menção «2.ª via» (DP 292/18, art. 8.º, n.º 5).
    if doc.doc_number and doc.doc_type in sales_print.EQUIVALENTS:
        db.execute(
            update(SalesDocument)
            .where(SalesDocument.id == doc.id)
            .values(print_count=SalesDocument.print_count + 1)
            .execution_options(synchronize_session=False)
        )
        db.commit()
        db.refresh(doc)
        reprint = doc.print_count > 1
    pdf = sales_print.build_document_pdf(company, doc, source=source, reprint=reprint)
    base = doc.doc_number or f"{doc.doc_type}-{doc.id}"
    fname = f"{base}.pdf".replace(" ", "_").replace("/", "-")
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{fname}"'},
    )


@router.get("/documents", response_model=Page[SalesDocumentSummaryOut], summary="Listar documentos de venda")
def list_documents(
    doc_type: str | None = None,
    status_: str | None = Query(None, alias="status"),
    customer_id: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    q: str | None = Query(None, description="Número do documento ou nome do cliente"),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ),
    db: Session = Depends(get_db),
):
    query = select(SalesDocument).where(SalesDocument.company_id == ctx.company.id)
    if doc_type:
        query = query.where(SalesDocument.doc_type == doc_type.upper())
    if status_:
        query = query.where(SalesDocument.status == status_)
    if customer_id:
        query = query.where(SalesDocument.customer_id == customer_id)
    if date_from:
        query = query.where(SalesDocument.issue_date >= date_from)
    if date_to:
        query = query.where(SalesDocument.issue_date <= date_to)
    if q:
        like = f"%{q}%"
        query = query.where(or_(SalesDocument.doc_number.ilike(like), SalesDocument.customer_name.ilike(like)))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    docs = db.scalars(
        query.order_by(SalesDocument.issue_date.desc(), SalesDocument.created_at.desc())
        .offset((page - 1) * size)
        .limit(size)
    ).all()
    return Page(items=docs, total=total, page=page, size=size)


@router.get("/documents/{doc_id}", response_model=SalesDocumentOut, summary="Consultar documento de venda")
def get_document(doc_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return SalesDocumentOut.build(_doc(db, ctx, doc_id))


@router.post("/documents", response_model=SalesDocumentOut, status_code=status.HTTP_201_CREATED,
             summary="Criar rascunho (totais calculados no servidor)")
def create_document(data: SalesDocumentIn, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    if SALES_DOC_TYPES.get(data.doc_type.upper(), None) and SALES_DOC_TYPES[data.doc_type.upper()].requires_source:
        raise AppError("sales.source_required", "Crie a nota de crédito a partir da factura (/convert).", 422, "doc_type")
    doc = svc.save_draft(db, ctx, data)
    svc.log_action(db, ctx, "create", doc, {"doc_type": doc.doc_type, "total": str(doc.total)})
    return _out(db, doc)


@router.put("/documents/{doc_id}", response_model=SalesDocumentOut, summary="Substituir rascunho")
def update_document(doc_id: str, data: SalesDocumentIn, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    doc = svc.save_draft(db, ctx, data, _doc(db, ctx, doc_id))
    svc.log_action(db, ctx, "update", doc, {"total": str(doc.total)})
    return _out(db, doc)


@router.delete("/documents/{doc_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Eliminar rascunho")
def delete_document(doc_id: str, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    svc.delete_draft(db, ctx, _doc(db, ctx, doc_id))
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/documents/{doc_id}/issue", response_model=SalesDocumentOut,
             summary="Emitir (idempotente: repetir não cria outro número)")
def issue_document(doc_id: str, ctx: CompanyContext = Depends(ISSUE), db: Session = Depends(get_db)):
    return _out(db, svc.issue(db, ctx, _doc(db, ctx, doc_id)))


@router.post("/documents/{doc_id}/approve", response_model=SalesDocumentOut,
             summary="Aprovar documento (desconto acima do limite)")
def approve_document(doc_id: str, ctx: CompanyContext = Depends(APPROVE), db: Session = Depends(get_db)):
    return _out(db, svc.approve(db, ctx, _doc(db, ctx, doc_id)))


@router.post("/documents/{doc_id}/reject", response_model=SalesDocumentOut, summary="Devolver a rascunho")
def reject_document(doc_id: str, data: ReasonIn, ctx: CompanyContext = Depends(APPROVE), db: Session = Depends(get_db)):
    return _out(db, svc.reject(db, ctx, _doc(db, ctx, doc_id), data.reason))


@router.post("/documents/{doc_id}/convert", response_model=SalesDocumentOut, status_code=status.HTTP_201_CREATED,
             summary="Converter (ex.: proposta→encomenda, encomenda→guia/factura, factura→nota de crédito)")
def convert_document(doc_id: str, data: ConvertIn, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    return _out(db, svc.convert(db, ctx, _doc(db, ctx, doc_id), data))


@router.post("/documents/{doc_id}/send", response_model=SalesDocumentOut, summary="Marcar proposta como enviada ao cliente")
def send_document(doc_id: str, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    return _out(db, svc.send_proposal(db, ctx, _doc(db, ctx, doc_id)))


@router.post("/documents/{doc_id}/expire", response_model=SalesDocumentOut, summary="Expirar proposta fora do prazo de validade")
def expire_document(doc_id: str, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    return _out(db, svc.expire_proposal(db, ctx, _doc(db, ctx, doc_id)))


@router.post("/documents/{doc_id}/duplicate", response_model=SalesDocumentOut, status_code=status.HTTP_201_CREATED,
             summary="Duplicar documento num novo rascunho (copia linhas e dados comerciais)")
def duplicate_document(doc_id: str, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    return _out(db, svc.duplicate(db, ctx, _doc(db, ctx, doc_id)))


@router.post("/documents/{doc_id}/decision", response_model=SalesDocumentOut, summary="Proposta aceite ou rejeitada")
def decide_proposal(doc_id: str, data: ProposalDecisionIn, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    return _out(db, svc.decide_proposal(db, ctx, _doc(db, ctx, doc_id), data.decision, data.reason))


@router.post("/documents/{doc_id}/cancel", response_model=SalesDocumentOut,
             summary="Anular proposta, encomenda ou guia (documentos fiscais: usar nota de crédito)")
def cancel_document(doc_id: str, data: ReasonIn, ctx: CompanyContext = Depends(CANCEL), db: Session = Depends(get_db)):
    return _out(db, svc.cancel(db, ctx, _doc(db, ctx, doc_id), data.reason))


# ---------------------------------------------------------------------------
# Devoluções de cliente (§4.4)
# ---------------------------------------------------------------------------
def _ret(db: Session, ctx: CompanyContext, return_id: str) -> CustomerReturn:
    return svc_ret.get_return(db, ctx, return_id)


def _ret_out(db: Session, ret: CustomerReturn) -> CustomerReturnOut:
    db.commit()
    db.refresh(ret)
    return CustomerReturnOut.model_validate(ret)


@router.post("/returns", response_model=CustomerReturnOut, status_code=status.HTTP_201_CREATED,
             summary="Abrir devolução de cliente a partir de uma factura")
def create_return(data: CustomerReturnIn, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    return _ret_out(db, svc_ret.create_return(db, ctx, data))


@router.get("/returns", response_model=list[CustomerReturnOut], summary="Listar devoluções de cliente")
def list_returns(source_document_id: str | None = None, status_: str | None = Query(None, alias="status"),
                 ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return [CustomerReturnOut.model_validate(r) for r in svc_ret.list_returns(db, ctx, status_, source_document_id)]


@router.get("/returns/{return_id}", response_model=CustomerReturnOut, summary="Ver devolução de cliente")
def get_return(return_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return CustomerReturnOut.model_validate(_ret(db, ctx, return_id))


@router.post("/returns/{return_id}/approve", response_model=CustomerReturnOut, summary="Aprovar devolução")
def approve_return(return_id: str, ctx: CompanyContext = Depends(APPROVE), db: Session = Depends(get_db)):
    return _ret_out(db, svc_ret.approve_return(db, ctx, _ret(db, ctx, return_id)))


@router.post("/returns/{return_id}/receive", response_model=CustomerReturnOut, summary="Marcar devolução como recebida")
def receive_return(return_id: str, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    return _ret_out(db, svc_ret.receive_return(db, ctx, _ret(db, ctx, return_id)))


@router.post("/returns/{return_id}/inspect", response_model=CustomerReturnOut,
             summary="Inspeccionar (define quantidades aceites; dá entrada em stock)")
def inspect_return(return_id: str, data: InspectIn, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    return _ret_out(db, svc_ret.inspect_return(db, ctx, _ret(db, ctx, return_id), data))


@router.post("/returns/{return_id}/credit", response_model=CustomerReturnOut,
             summary="Creditar (gera a nota de crédito das quantidades aceites)")
def credit_return(return_id: str, data: CreditReturnIn, ctx: CompanyContext = Depends(ISSUE), db: Session = Depends(get_db)):
    ret = _ret(db, ctx, return_id)
    svc_ret.credit_return(db, ctx, ret, data)
    return _ret_out(db, ret)


@router.post("/returns/{return_id}/cancel", response_model=CustomerReturnOut, summary="Anular devolução (antes da inspecção)")
def cancel_return(return_id: str, data: ReasonIn, ctx: CompanyContext = Depends(CANCEL), db: Session = Depends(get_db)):
    return _ret_out(db, svc_ret.cancel_return(db, ctx, _ret(db, ctx, return_id), data.reason))


# ---------------------------------------------------------------------------
# Relatório (§4.7): documentos fiscais emitidos, na moeda base, NC a subtrair.
# ---------------------------------------------------------------------------
@router.get("/reports/summary", response_model=SalesReportOut, summary="Resumo de vendas")
def sales_summary(
    date_from: date,
    date_to: date,
    group_by: Literal["customer", "item", "salesperson", "month", "doc_type", "cost_center", "project"] = "customer",
    ctx: CompanyContext = Depends(require_permission("sales.reports.read")),
    db: Session = Depends(get_db),
):
    if date_to < date_from:
        raise AppError("report.dates", "A data final é anterior à inicial.", 422, "date_to")
    counted = [k for k, v in SALES_DOC_TYPES.items() if v.sign != 0]
    docs = db.scalars(
        select(SalesDocument).where(
            SalesDocument.company_id == ctx.company.id,
            SalesDocument.doc_type.in_(counted),
            SalesDocument.number.is_not(None),
            SalesDocument.status != "cancelled",
            SalesDocument.issue_date.between(date_from, date_to),
        )
    ).all()

    acc: dict[str, dict] = defaultdict(
        lambda: {"docs": set(), "qty": Decimal(0), "base": Decimal(0), "tax": Decimal(0), "cost": Decimal(0)})
    for doc in docs:
        sign = SALES_DOC_TYPES[doc.doc_type].sign
        rate = doc.exchange_rate
        if group_by == "item":
            for line in doc.lines:
                row = acc[line.item_id]
                row["docs"].add(doc.id)
                row["qty"] += sign * line.quantity
                row["base"] += sign * svc.money(line.base_amount * rate)
                row["tax"] += sign * svc.money(line.tax_amount * rate)
                row["cost"] += sign * svc.money(line.cost_amount)  # o custo do stock já está em moeda base
            continue
        key = {
            "customer": doc.customer_id,
            "salesperson": doc.salesperson_id or "-",
            "month": doc.issue_date.strftime("%Y-%m"),
            "doc_type": doc.doc_type,
            "cost_center": doc.cost_center_id or "-",
            "project": doc.project_id or "-",
        }[group_by]
        row = acc[key]
        row["docs"].add(doc.id)
        row["base"] += sign * svc.money(doc.tax_base * rate)
        row["tax"] += sign * svc.money(doc.tax_total * rate)
        row["cost"] += sign * svc.money(sum((l.cost_amount for l in doc.lines), Decimal(0)))

    labels = _labels(db, ctx, group_by, acc.keys())
    rows = [
        ReportRow(
            key=k, label=labels.get(k, k), documents=len(v["docs"]),
            quantity=v["qty"] if group_by == "item" else None,
            base=v["base"], tax=v["tax"], total=v["base"] + v["tax"],
            cost=v["cost"], margin=v["base"] - v["cost"],
        )
        for k, v in acc.items()
    ]
    rows.sort(key=lambda r: r.total, reverse=True)
    base = sum((r.base for r in rows), Decimal(0))
    tax = sum((r.tax for r in rows), Decimal(0))
    cost = sum((r.cost for r in rows), Decimal(0))
    totals = ReportRow(key="total", label="Total", documents=len(docs), base=base, tax=tax,
                       total=base + tax, cost=cost, margin=base - cost)
    return SalesReportOut(group_by=group_by, date_from=date_from, date_to=date_to,
                          currency=ctx.company.base_currency, rows=rows, totals=totals)


def _labels(db: Session, ctx: CompanyContext, group_by: str, keys) -> dict[str, str]:
    keys = [k for k in keys if k != "-"]
    if group_by == "customer":
        return dict(db.execute(select(Customer.id, Customer.name).where(Customer.id.in_(keys))).all())
    if group_by == "item":
        return {i: f"{c} — {d}" for i, c, d in db.execute(select(Item.id, Item.code, Item.description).where(Item.id.in_(keys))).all()}
    if group_by == "salesperson":
        return {**dict(db.execute(select(Salesperson.id, Salesperson.name).where(Salesperson.id.in_(keys))).all()), "-": "Sem vendedor"}
    if group_by == "doc_type":
        return {k: SALES_DOC_TYPES[k].name for k in keys}
    if group_by == "cost_center":
        return {**dict(db.execute(select(CostCenter.id, CostCenter.name).where(CostCenter.id.in_(keys))).all()), "-": "Sem centro de custo"}
    if group_by == "project":
        return {**dict(db.execute(select(Project.id, Project.name).where(Project.id.in_(keys))).all()), "-": "Sem projecto"}
    return {}
