from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from app.schemas.common import ORMModel
from app.schemas.lots import LotIn, LotOut
from app.schemas.masterdata import RetentionTaxType

Qty = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=4)]
Price = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=4)]
Pct = Annotated[Decimal, Field(ge=0, le=100, max_digits=7, decimal_places=4)]


class SalesLineIn(BaseModel):
    item_id: str
    quantity: Qty
    unit_price: Price | None = Field(default=None, description="Omitido: lista de preços do cliente ou preço do artigo")
    discount_pct: Pct | None = None
    tax_code_id: str | None = Field(default=None, description="Omitido: imposto do artigo")
    retention_rate: Pct | None = Field(default=None, description="Retenção na fonte (%); omitido: a do artigo")
    retention_tax_type: RetentionTaxType | None = Field(default=None, description="Imposto retido; omitido: o do artigo")
    description: str | None = Field(default=None, max_length=300)
    source_line_id: str | None = None
    lots: list[LotIn] = Field(default=[], max_length=1000,
                              description="Só na guia (GR). Omitido: saem primeiro os lotes que expiram antes")


class SalesDocumentIn(BaseModel):
    doc_type: str = Field(min_length=1, max_length=10)
    series_id: str | None = Field(default=None, description="Omitido: série por defeito do ano (criada automaticamente)")
    customer_id: str
    issue_date: date | None = Field(default=None, description="Omitido: hoje")
    due_date: date | None = None
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    exchange_rate: Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=6)] | None = None
    price_list_id: str | None = None
    salesperson_id: str | None = None
    cost_center_id: str | None = None
    project_id: str | None = None
    warehouse_id: str | None = Field(default=None, description="Armazém de reserva/expedição; omitido: o por omissão")
    payment_terms_days: int | None = Field(default=None, ge=0, le=365)
    valid_until: date | None = Field(default=None, description="Prazo de validade da proposta")
    delivery_address: str | None = Field(default=None, max_length=400)
    reason: str | None = Field(default=None, max_length=300)
    notes: str | None = Field(default=None, max_length=1000)
    lines: list[SalesLineIn] = Field(min_length=1, max_length=500)


class ConvertLineIn(BaseModel):
    source_line_id: str
    quantity: Qty
    lots: list[LotIn] = Field(default=[], max_length=1000)


class ConvertIn(BaseModel):
    target_type: str
    series_id: str | None = Field(default=None, description="Omitido: série por defeito do ano (criada automaticamente)")
    issue_date: date | None = None
    reason: str | None = Field(default=None, max_length=300)
    lines: list[ConvertLineIn] | None = Field(default=None, description="Omitido: todas as quantidades pendentes")


class ReasonIn(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


class ProposalDecisionIn(BaseModel):
    decision: Literal["accepted", "rejected"]
    reason: str | None = Field(default=None, max_length=300)


class SalesLineOut(ORMModel):
    id: str
    line_no: int
    item_id: str
    item_code: str
    description: str
    is_service: bool
    unit_code: str
    quantity: Decimal
    unit_price: Decimal
    discount_pct: Decimal
    tax_code_id: str
    tax_code: str
    tax_rate: Decimal
    retention_rate: Decimal
    exemption_code: str | None
    exemption_reason: str | None
    gross_amount: Decimal
    discount_amount: Decimal
    base_amount: Decimal
    tax_amount: Decimal
    retention_amount: Decimal
    retention_tax_type: str | None
    cost_amount: Decimal
    line_total: Decimal
    source_line_id: str | None
    qty_converted: Decimal
    qty_delivered: Decimal
    qty_invoiced: Decimal
    qty_credited: Decimal
    lots: list[LotOut] | None = None


class TaxSummary(BaseModel):
    tax_code: str
    tax_rate: Decimal
    exemption_code: str | None
    base: Decimal
    tax: Decimal


class SalesDocumentSummaryOut(ORMModel):
    id: str
    doc_type: str
    doc_number: str | None
    status: str
    issue_date: date
    due_date: date | None
    customer_id: str
    customer_name: str
    customer_nif: str | None
    currency: str
    total: Decimal
    source_document_id: str | None
    created_at: datetime


class SalesDocumentOut(SalesDocumentSummaryOut):
    series_id: str
    number: int | None
    customer_address: str | None
    delivery_address: str | None
    salesperson_id: str | None
    price_list_id: str | None
    cost_center_id: str | None
    cost_center_code: str | None
    project_id: str | None
    project_code: str | None
    warehouse_id: str | None
    exchange_rate: Decimal
    payment_terms_days: int
    reason: str | None
    notes: str | None
    gross_total: Decimal
    discount_total: Decimal
    tax_base: Decimal
    tax_total: Decimal
    retention_total: Decimal
    net_total: Decimal
    valid_until: date | None
    sent_at: datetime | None
    # Assinatura fiscal SAF-T (AO): Hash completo e versão da chave (HashControl). "0" = não assinado.
    hash: str | None = None
    hash_control: str | None = None
    issued_at: datetime | None
    issued_by: str | None
    submitted_by: str | None
    approved_by: str | None
    approved_at: datetime | None
    cancelled_at: datetime | None
    lines: list[SalesLineOut]
    tax_summary: list[TaxSummary] = []

    @classmethod
    def build(cls, doc) -> "SalesDocumentOut":
        out = cls.model_validate(doc)
        groups: dict[tuple, list[Decimal]] = defaultdict(lambda: [Decimal(0), Decimal(0)])
        for line in doc.lines:
            key = (line.tax_code, line.tax_rate, line.exemption_code)
            groups[key][0] += line.base_amount
            groups[key][1] += line.tax_amount
        out.tax_summary = [
            TaxSummary(tax_code=k[0], tax_rate=k[1], exemption_code=k[2], base=v[0], tax=v[1])
            for k, v in sorted(groups.items(), key=lambda kv: kv[0][0])
        ]
        return out


class ReportRow(BaseModel):
    key: str
    label: str
    documents: int
    quantity: Decimal | None = None
    base: Decimal
    tax: Decimal
    total: Decimal
    cost: Decimal = Decimal(0)
    margin: Decimal = Decimal(0)


class SalesReportOut(BaseModel):
    group_by: str
    date_from: date
    date_to: date
    currency: str
    rows: list[ReportRow]
    totals: ReportRow


# --- Devoluções de cliente (§4.4) -------------------------------------------
AcceptQty = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=4)]


class ReturnLineIn(BaseModel):
    source_line_id: str = Field(description="Linha da factura a devolver")
    quantity: Qty


class CustomerReturnIn(BaseModel):
    source_document_id: str = Field(description="Factura (FT/FR) a devolver")
    warehouse_id: str | None = Field(default=None, description="Armazém de entrada; omitido: o por omissão")
    reason: str = Field(min_length=3, max_length=300)
    notes: str | None = Field(default=None, max_length=1000)
    lines: list[ReturnLineIn] = Field(min_length=1, max_length=500)


class InspectLineIn(BaseModel):
    line_id: str = Field(description="Linha da devolução")
    accepted_quantity: AcceptQty
    lots: list[LotIn] = Field(default=[], max_length=1000,
                              description="Omitido: os da guia de origem, quando não há dúvida sobre quais voltam")


class InspectIn(BaseModel):
    lines: list[InspectLineIn] = Field(default_factory=list,
                                       description="Quantidades aceites; linhas omitidas aceitam a totalidade devolvida")


class CreditReturnIn(BaseModel):
    series_id: str | None = Field(default=None, description="Série da nota de crédito; omitido: a por defeito do ano")
    issue_date: date | None = None


class ReturnLineOut(ORMModel):
    id: str
    line_no: int
    source_line_id: str
    item_id: str
    item_code: str
    description: str
    is_service: bool
    quantity: Decimal
    accepted_quantity: Decimal
    unit_cost: Decimal


class CustomerReturnOut(ORMModel):
    id: str
    doc_number: str | None
    status: str
    source_document_id: str
    customer_id: str
    customer_name: str
    warehouse_id: str | None
    credit_note_id: str | None
    reason: str
    notes: str | None
    request_date: date
    approved_at: datetime | None
    received_at: datetime | None
    inspected_at: datetime | None
    credited_at: datetime | None
    created_at: datetime
    lines: list[ReturnLineOut]
