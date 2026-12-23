from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, EmailStr, Field, model_validator

from app.schemas.common import ORMModel
from app.schemas.lots import LotIn, LotOut

Code = Annotated[str, Field(min_length=1, max_length=30, pattern=r"^[A-Za-z0-9_.\-]+$")]
Qty = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=4)]
Price = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=4)]
Pct = Annotated[Decimal, Field(ge=0, le=100, max_digits=7, decimal_places=4)]


# ---------- Fornecedores ----------
class SupplierIn(BaseModel):
    code: Code
    legal_name: str = Field(min_length=2, max_length=200)
    nif: str | None = Field(default=None, max_length=30)
    country: str = Field(default="AO", min_length=2, max_length=2)
    email: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=50)
    address: str | None = Field(default=None, max_length=300)
    city: str | None = Field(default=None, max_length=100)
    payment_terms_days: int = Field(default=30, ge=0, le=365)
    currency: str = Field(default="AOA", min_length=3, max_length=3)
    status: Literal["active", "inactive"] = "active"


class SupplierOut(ORMModel):
    id: str
    code: str
    legal_name: str
    nif: str | None
    country: str
    email: str | None
    phone: str | None
    address: str | None
    city: str | None
    payment_terms_days: int
    currency: str
    status: str


class ContactIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    role: str | None = Field(default=None, max_length=100)
    email: EmailStr | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=50)
    is_primary: bool = False
    receives_quotations: bool = Field(default=False, description="Recebe por email os pedidos de cotação")


class ContactOut(ORMModel):
    id: str
    name: str
    role: str | None
    email: str | None
    phone: str | None
    is_primary: bool
    receives_quotations: bool


class BankAccountIn(BaseModel):
    bank_name: str = Field(min_length=2, max_length=100)
    holder: str | None = Field(default=None, max_length=200, description="Titular")
    iban: str | None = Field(default=None, max_length=50)
    account_number: str | None = Field(default=None, max_length=50)
    swift: str | None = Field(default=None, min_length=8, max_length=11)
    currency: str | None = Field(default=None, min_length=3, max_length=3, description="Omitido: a do fornecedor")
    is_primary: bool = False


class BankAccountOut(ORMModel):
    id: str
    bank_name: str
    holder: str | None
    iban: str | None
    account_number: str | None
    swift: str | None
    currency: str
    is_primary: bool
    updated_at: datetime


Score = Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]


class EvaluationIn(BaseModel):
    period_start: date | None = Field(default=None, description="Por omissão, 1 de Janeiro")
    period_end: date | None = Field(default=None, description="Por omissão, hoje")
    delivery_score: Score | None = Field(default=None, description="Prazo; omitido: calculado das recepções")
    quality_score: Score | None = Field(default=None, description="Qualidade; omitido: calculado das devoluções")
    price_score: Score | None = None
    service_score: Score | None = None
    comments: str | None = Field(default=None, max_length=1000)


class EvaluationOut(ORMModel):
    id: str
    period_start: date
    period_end: date
    delivery_score: Decimal | None
    quality_score: Decimal | None
    price_score: Decimal | None
    service_score: Decimal | None
    score: Decimal
    comments: str | None
    created_at: datetime


class SupplierPerformanceOut(BaseModel):
    supplier_id: str
    date_from: date
    date_to: date
    receipts: int
    receipts_on_time: int
    receipts_late: int
    average_days_late: Decimal
    quantity_received: Decimal
    quantity_returned: Decimal
    quotations_invited: int
    quotations_answered: int
    delivery_score: Decimal | None
    quality_score: Decimal | None


# ---------- Requisições ----------
class RequisitionLineIn(BaseModel):
    item_id: str
    quantity: Qty
    estimated_price: Price | None = None
    note: str | None = Field(default=None, max_length=300)


class RequisitionIn(BaseModel):
    department: str = Field(min_length=1, max_length=100)
    requester: str = Field(min_length=1, max_length=200)
    warehouse_id: str | None = Field(default=None, description="Armazém a abastecer; conta para o stock mínimo")
    cost_center: str | None = Field(default=None, max_length=60)
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    justification: str | None = Field(default=None, max_length=500)
    needed_date: date | None = None
    requisition_date: date | None = None
    lines: list[RequisitionLineIn] = Field(min_length=1)


class ReplenishmentRequisitionIn(BaseModel):
    warehouse_id: str
    item_ids: list[str] = Field(default=[], max_length=1000, description="Vazio: tudo o que está em falta")
    department: str = Field(default="Armazém", min_length=1, max_length=100)
    requester: str | None = Field(default=None, min_length=1, max_length=200, description="Omitido: o utilizador")
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    justification: str | None = Field(default=None, max_length=500)
    needed_date: date | None = None


class RequisitionLineOut(ORMModel):
    id: str
    item_id: str
    item_code: str
    description: str
    quantity: Decimal
    estimated_price: Decimal
    note: str | None


class RequisitionOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    status: str
    department: str
    requester: str
    warehouse_id: str | None
    cost_center: str | None
    priority: str
    justification: str | None
    needed_date: date | None
    requisition_date: date
    lines: list[RequisitionLineOut]


# ---------- Pedidos de cotação ----------
class QuotationWeights(BaseModel):
    """Pesos (%) da comparação ponderada; têm de somar 100."""

    price: Pct = Decimal(50)
    delivery: Pct = Decimal(15)
    warranty: Pct = Decimal(10)
    quality: Pct = Decimal(10)
    compliance: Pct = Decimal(10)
    history: Pct = Decimal(5)

    @model_validator(mode="after")
    def _sum_100(self):
        if self.price + self.delivery + self.warranty + self.quality + self.compliance + self.history != 100:
            raise ValueError("Os pesos têm de somar 100.")
        return self


class QuotationRequestLineIn(BaseModel):
    item_id: str
    quantity: Qty
    specification: str | None = Field(default=None, max_length=500)


class QuotationRequestIn(BaseModel):
    requisition_id: str | None = None
    request_date: date | None = None
    deadline: date
    delivery_location: str | None = Field(default=None, max_length=300)
    terms: str | None = Field(default=None, max_length=1000)
    weights: QuotationWeights = Field(default_factory=QuotationWeights)
    supplier_ids: list[str] = []
    lines: list[QuotationRequestLineIn] = []  # vazio com requisição = as linhas da requisição


class QuotationInviteIn(BaseModel):
    supplier_id: str


class QuotationDeclineIn(BaseModel):
    supplier_id: str
    reason: str | None = Field(default=None, max_length=300)


class QuotationRequestLineOut(ORMModel):
    id: str
    line_no: int
    item_id: str
    item_code: str
    description: str
    quantity: Decimal
    specification: str | None


class QuotationSupplierOut(ORMModel):
    supplier_id: str
    status: str
    emailed_to: str | None
    emailed_at: datetime | None


class QuotationEmailIn(BaseModel):
    supplier_ids: list[str] | None = Field(default=None, description="Omitido: os convidados que ainda não receberam nem responderam")


class QuotationRequestOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    status: str
    requisition_id: str | None
    request_date: date
    deadline: date
    delivery_location: str | None
    terms: str | None
    weight_price: Decimal
    weight_delivery: Decimal
    weight_warranty: Decimal
    weight_quality: Decimal
    weight_compliance: Decimal
    weight_history: Decimal
    sent_at: datetime | None
    selected_at: datetime | None
    selection_reason: str | None
    reason: str | None
    lines: list[QuotationRequestLineOut]
    suppliers: list[QuotationSupplierOut]


class QuotationLineIn(BaseModel):
    request_line_id: str
    unit_price: Price
    discount_pct: Pct = Decimal(0)
    tax_code_id: str | None = None


class QuotationUpdate(BaseModel):
    supplier_reference: str | None = Field(default=None, max_length=60)
    received_date: date | None = None
    valid_until: date | None = None
    delivery_days: int = Field(ge=0, le=3650)
    warranty_months: int = Field(default=0, ge=0, le=600)
    payment_terms_days: int | None = Field(default=None, ge=0, le=365)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    exchange_rate: Decimal | None = Field(default=None, gt=0)
    notes: str | None = Field(default=None, max_length=1000)
    lines: list[QuotationLineIn] = Field(min_length=1)


class QuotationIn(QuotationUpdate):
    supplier_id: str


class QuotationScoresIn(BaseModel):
    quality_score: Pct | None = None
    compliance_score: Pct | None = None
    history_score: Pct | None = None


class QuotationLineOut(ORMModel):
    id: str
    request_line_id: str
    item_id: str
    item_code: str
    description: str
    quantity: Decimal
    unit_price: Decimal
    discount_pct: Decimal
    tax_rate: Decimal
    base_amount: Decimal
    tax_amount: Decimal


class QuotationOut(ORMModel):
    id: str
    request_id: str
    supplier_id: str
    status: str
    supplier_reference: str | None
    received_date: date
    valid_until: date | None
    delivery_days: int
    warranty_months: int
    payment_terms_days: int
    currency: str
    exchange_rate: Decimal
    gross_total: Decimal
    discount_total: Decimal
    tax_base: Decimal
    tax_total: Decimal
    total: Decimal
    quality_score: Decimal | None
    compliance_score: Decimal | None
    history_score: Decimal | None
    notes: str | None
    lines: list[QuotationLineOut]


class QuotationComparisonRow(BaseModel):
    quotation_id: str
    supplier_id: str
    supplier_name: str
    status: str
    currency: str
    total: Decimal
    net_total_base: Decimal
    delivery_days: int
    warranty_months: int
    payment_terms_days: int
    valid_until: date | None
    late: bool
    eligible: bool
    problems: list[str]
    missing_scores: list[str]
    scores: dict[str, Decimal] | None
    weighted_score: Decimal | None
    rank: int | None


class QuotationComparisonOut(BaseModel):
    request_id: str
    doc_number: str | None
    status: str
    weights: dict[str, Decimal]
    average_net_base: Decimal | None
    saving_vs_average: Decimal | None
    recommended_quotation_id: str | None
    quotations: list[QuotationComparisonRow]


class QuotationOrderIn(BaseModel):
    warehouse_id: str
    order_date: date | None = None


# ---------- Encomendas ----------
class OrderLineIn(BaseModel):
    item_id: str
    description: str | None = Field(default=None, max_length=200)
    quantity: Qty
    unit_price: Price
    discount_pct: Pct = Decimal(0)
    tax_code_id: str | None = None


class OrderIn(BaseModel):
    supplier_id: str
    warehouse_id: str
    requisition_id: str | None = None
    order_date: date | None = None
    expected_date: date | None = None
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    exchange_rate: Decimal | None = Field(default=None, gt=0)
    payment_terms_days: int | None = Field(default=None, ge=0, le=365)
    lines: list[OrderLineIn] = Field(min_length=1)


class OrderLineOut(ORMModel):
    id: str
    item_id: str
    item_code: str
    description: str
    quantity: Decimal
    unit_price: Decimal
    discount_pct: Decimal
    tax_rate: Decimal
    base_amount: Decimal
    tax_amount: Decimal
    qty_received: Decimal
    qty_invoiced: Decimal


class OrderOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    status: str
    supplier_id: str
    supplier_name: str | None
    warehouse_id: str
    requisition_id: str | None
    quotation_id: str | None
    order_date: date
    expected_date: date | None
    currency: str
    payment_terms_days: int
    gross_total: Decimal
    discount_total: Decimal
    tax_base: Decimal
    tax_total: Decimal
    total: Decimal
    lines: list[OrderLineOut]


# ---------- Recepções ----------
class ReceiptLineIn(BaseModel):
    order_line_id: str
    quantity: Qty
    lots: list[LotIn] = Field(default=[], max_length=1000)


class ReceiptIn(BaseModel):
    receipt_date: date | None = None
    notes: str | None = Field(default=None, max_length=300)
    lines: list[ReceiptLineIn] = []  # vazio = recebe tudo o que falta


class ReceiptLineOut(ORMModel):
    id: str
    order_line_id: str
    item_id: str
    quantity: Decimal
    unit_cost: Decimal
    lots: list[LotOut] | None = None


class ReceiptOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    status: str
    order_id: str
    supplier_id: str
    warehouse_id: str
    receipt_date: date
    notes: str | None
    lines: list[ReceiptLineOut]


# ---------- Facturas de fornecedor ----------
class InvoiceLineIn(BaseModel):
    item_id: str
    order_line_id: str | None = None  # obrigatório só se o artigo se repetir na encomenda
    description: str | None = Field(default=None, max_length=200)
    quantity: Qty
    unit_price: Price
    discount_pct: Pct = Decimal(0)
    tax_code_id: str | None = None


class InvoiceIn(BaseModel):
    supplier_id: str
    supplier_invoice_number: str = Field(min_length=1, max_length=60)
    order_id: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    exchange_rate: Decimal | None = Field(default=None, gt=0)
    lines: list[InvoiceLineIn] = []  # vazio com encomenda = o que falta facturar


class InvoiceLineOut(ORMModel):
    id: str
    item_id: str
    item_code: str
    description: str
    quantity: Decimal
    unit_price: Decimal
    discount_pct: Decimal
    tax_rate: Decimal
    base_amount: Decimal
    tax_amount: Decimal


class InvoiceOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    status: str
    supplier_id: str
    supplier_invoice_number: str
    order_id: str | None
    invoice_date: date
    due_date: date | None
    currency: str
    gross_total: Decimal
    discount_total: Decimal
    tax_base: Decimal
    tax_total: Decimal
    total: Decimal
    lines: list[InvoiceLineOut]


class ReasonIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


class DecisionIn(BaseModel):
    decision: Literal["approved", "rejected"]
    reason: str | None = Field(default=None, max_length=300)


# ---------- Devoluções a fornecedor ----------
class ReturnLineIn(BaseModel):
    item_id: str
    description: str | None = Field(default=None, max_length=200)
    quantity: Qty
    unit_price: Price
    tax_code_id: str | None = None
    lots: list[LotIn] = Field(default=[], max_length=1000)


class ReturnIn(BaseModel):
    supplier_id: str
    warehouse_id: str | None = None
    invoice_id: str | None = None
    return_date: date | None = None
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    reason: str | None = Field(default=None, max_length=300)
    lines: list[ReturnLineIn] = Field(min_length=1)


class ReturnLineOut(ORMModel):
    id: str
    item_id: str
    item_code: str
    description: str
    quantity: Decimal
    unit_price: Decimal
    tax_rate: Decimal
    base_amount: Decimal
    tax_amount: Decimal
    line_total: Decimal
    lots: list[LotOut] | None = None


class ReturnOut(ORMModel):
    id: str
    number: int | None
    doc_number: str | None
    status: str
    supplier_id: str
    warehouse_id: str
    invoice_id: str | None
    return_date: date
    currency: str
    tax_base: Decimal
    tax_total: Decimal
    total: Decimal
    reason: str | None
    stock_movement_id: str | None
    lines: list[ReturnLineOut]
