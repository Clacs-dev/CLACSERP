"""Modelos de Gestão de Compras (doc. mestre §7, Fase 3).

MVP do ciclo de aquisição: fornecedores, requisições internas, encomendas a fornecedor,
recepções de mercadoria (entram no stock) e facturas de fornecedor (geram evento para Contas Correntes).
Fase 3b: pedidos de cotação com comparação ponderada, devoluções e avaliação de fornecedores.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin, VersionMixin

ZERO = Decimal(0)


class Supplier(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "suppliers"
    __table_args__ = (UniqueConstraint("company_id", "code", name="uq_suppliers_company_code"),)

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    legal_name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    nif: Mapped[str | None] = mapped_column(String(30), index=True)
    country: Mapped[str] = mapped_column(String(2), default="AO", nullable=False)
    email: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(50))
    address: Mapped[str | None] = mapped_column(String(300))
    city: Mapped[str | None] = mapped_column(String(100))
    payment_terms_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="AOA", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


class SupplierContact(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "supplier_contacts"

    supplier_id: Mapped[str] = mapped_column(String(36), ForeignKey("suppliers.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    role: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(50))
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    receives_quotations: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)  # pedidos de cotação


class SupplierBankAccount(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Conta bancária do fornecedor. Editar exige permissão própria: trocar um IBAN é a fraude mais comum."""

    __tablename__ = "supplier_bank_accounts"

    supplier_id: Mapped[str] = mapped_column(String(36), ForeignKey("suppliers.id"), nullable=False, index=True)
    bank_name: Mapped[str] = mapped_column(String(100), nullable=False)
    holder: Mapped[str | None] = mapped_column(String(200))
    iban: Mapped[str | None] = mapped_column(String(34))
    account_number: Mapped[str | None] = mapped_column(String(50))
    swift: Mapped[str | None] = mapped_column(String(11))
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class SupplierEvaluation(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Avaliação de um fornecedor num período, de 0 a 100 por critério. `score` é a média dos critérios dados."""

    __tablename__ = "supplier_evaluations"

    supplier_id: Mapped[str] = mapped_column(String(36), ForeignKey("suppliers.id"), nullable=False, index=True)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    delivery_score: Mapped[Decimal | None] = mapped_column(DecimalType(7, 2))
    quality_score: Mapped[Decimal | None] = mapped_column(DecimalType(7, 2))
    price_score: Mapped[Decimal | None] = mapped_column(DecimalType(7, 2))
    service_score: Mapped[Decimal | None] = mapped_column(DecimalType(7, 2))
    score: Mapped[Decimal] = mapped_column(DecimalType(7, 2), nullable=False)
    comments: Mapped[str | None] = mapped_column(String(1000))


# ---------------------------------------------------------------------------
# Requisição interna
# ---------------------------------------------------------------------------
class Requisition(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    __tablename__ = "purchase_requisitions"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    department: Mapped[str] = mapped_column(String(100), nullable=False)
    requester: Mapped[str] = mapped_column(String(200), nullable=False)
    # Armazém a abastecer (opcional): com ele, a requisição pendente conta para a reposição do stock mínimo.
    warehouse_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"))
    cost_center: Mapped[str | None] = mapped_column(String(60))
    priority: Mapped[str] = mapped_column(String(10), default="normal", nullable=False)
    justification: Mapped[str | None] = mapped_column(String(500))
    needed_date: Mapped[date | None] = mapped_column(Date)
    requisition_date: Mapped[date] = mapped_column(Date, nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(36))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(String(300))

    lines: Mapped[list["RequisitionLine"]] = relationship(
        back_populates="requisition", cascade="all, delete-orphan", lazy="selectin"
    )


class RequisitionLine(IdMixin, Base):
    __tablename__ = "purchase_requisition_lines"

    requisition_id: Mapped[str] = mapped_column(String(36), ForeignKey("purchase_requisitions.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    item_code: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    estimated_price: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    note: Mapped[str | None] = mapped_column(String(300))

    requisition: Mapped[Requisition] = relationship(back_populates="lines")


# ---------------------------------------------------------------------------
# Pedido de cotação e propostas dos fornecedores (§7.3)
# ---------------------------------------------------------------------------
class QuotationRequest(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    __tablename__ = "purchase_rfqs"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    # draft → sent → responding → received → in_analysis → selected → closed (+ cancelled)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    requisition_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("purchase_requisitions.id"), index=True)
    request_date: Mapped[date] = mapped_column(Date, nullable=False)
    deadline: Mapped[date] = mapped_column(Date, nullable=False)
    delivery_location: Mapped[str | None] = mapped_column(String(300))
    terms: Mapped[str | None] = mapped_column(String(1000))
    # pesos da comparação ponderada, em %; somam 100
    weight_price: Mapped[Decimal] = mapped_column(DecimalType(7, 4), nullable=False)
    weight_delivery: Mapped[Decimal] = mapped_column(DecimalType(7, 4), nullable=False)
    weight_warranty: Mapped[Decimal] = mapped_column(DecimalType(7, 4), nullable=False)
    weight_quality: Mapped[Decimal] = mapped_column(DecimalType(7, 4), nullable=False)
    weight_compliance: Mapped[Decimal] = mapped_column(DecimalType(7, 4), nullable=False)
    weight_history: Mapped[Decimal] = mapped_column(DecimalType(7, 4), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    selected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    selected_by: Mapped[str | None] = mapped_column(String(36))
    selection_reason: Mapped[str | None] = mapped_column(String(300))
    reason: Mapped[str | None] = mapped_column(String(300))

    lines: Mapped[list["QuotationRequestLine"]] = relationship(
        back_populates="request", cascade="all, delete-orphan", lazy="selectin",
        order_by="QuotationRequestLine.line_no",
    )
    suppliers: Mapped[list["QuotationSupplier"]] = relationship(
        back_populates="request", cascade="all, delete-orphan", lazy="selectin"
    )


class QuotationRequestLine(IdMixin, Base):
    __tablename__ = "purchase_rfq_lines"

    request_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("purchase_rfqs.id", ondelete="CASCADE"), index=True)
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    item_code: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    specification: Mapped[str | None] = mapped_column(String(500))

    request: Mapped[QuotationRequest] = relationship(back_populates="lines")


class QuotationSupplier(IdMixin, Base):
    """Fornecedor convidado a responder a um pedido de cotação."""

    __tablename__ = "purchase_rfq_suppliers"
    __table_args__ = (UniqueConstraint("request_id", "supplier_id", name="uq_rfq_suppliers_request_supplier"),)

    request_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("purchase_rfqs.id", ondelete="CASCADE"), index=True)
    supplier_id: Mapped[str] = mapped_column(String(36), ForeignKey("suppliers.id"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="invited", nullable=False)  # invited|responded|declined
    # Último envio do pedido por email. Diz que saiu para o servidor de email, não que foi lido.
    emailed_to: Mapped[str | None] = mapped_column(String(1000))
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    request: Mapped[QuotationRequest] = relationship(back_populates="suppliers")


class Quotation(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Proposta de um fornecedor convidado (uma por fornecedor e pedido; revê-se até à selecção)."""

    __tablename__ = "purchase_quotations"
    __table_args__ = (UniqueConstraint("request_id", "supplier_id", name="uq_quotations_request_supplier"),)

    request_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("purchase_rfqs.id"), nullable=False, index=True)
    supplier_id: Mapped[str] = mapped_column(String(36), ForeignKey("suppliers.id"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="received", nullable=False)  # received|selected|rejected
    supplier_reference: Mapped[str | None] = mapped_column(String(60))
    received_date: Mapped[date] = mapped_column(Date, nullable=False)
    valid_until: Mapped[date | None] = mapped_column(Date)
    delivery_days: Mapped[int] = mapped_column(Integer, nullable=False)
    warranty_months: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    payment_terms_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="AOA", nullable=False)
    exchange_rate: Mapped[Decimal] = mapped_column(DecimalType(18, 6), default=Decimal(1), nullable=False)
    gross_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    discount_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_base: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    # pontuações 0-100 dadas pelo comprador (critérios que não saem dos números da proposta)
    quality_score: Mapped[Decimal | None] = mapped_column(DecimalType(7, 4))
    compliance_score: Mapped[Decimal | None] = mapped_column(DecimalType(7, 4))
    history_score: Mapped[Decimal | None] = mapped_column(DecimalType(7, 4))
    notes: Mapped[str | None] = mapped_column(String(1000))

    lines: Mapped[list["QuotationLine"]] = relationship(
        back_populates="quotation", cascade="all, delete-orphan", lazy="selectin"
    )


class QuotationLine(IdMixin, Base):
    __tablename__ = "purchase_quotation_lines"
    __table_args__ = (UniqueConstraint("quotation_id", "request_line_id", name="uq_quotation_lines_quotation_line"),)

    quotation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("purchase_quotations.id", ondelete="CASCADE"), index=True)
    request_line_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("purchase_rfq_lines.id"), nullable=False)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    item_code: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    discount_pct: Mapped[Decimal] = mapped_column(DecimalType(7, 4), default=ZERO, nullable=False)
    tax_code_id: Mapped[str] = mapped_column(String(36), ForeignKey("tax_codes.id"), nullable=False)
    tax_rate: Mapped[Decimal] = mapped_column(DecimalType(7, 4), default=ZERO, nullable=False)
    base_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)

    quotation: Mapped[Quotation] = relationship(back_populates="lines")


# ---------------------------------------------------------------------------
# Encomenda a fornecedor
# ---------------------------------------------------------------------------
class PurchaseOrder(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    __tablename__ = "purchase_orders"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    supplier_id: Mapped[str] = mapped_column(String(36), ForeignKey("suppliers.id"), nullable=False, index=True)
    supplier_name: Mapped[str | None] = mapped_column(String(200))
    supplier_nif: Mapped[str | None] = mapped_column(String(30))
    warehouse_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"), nullable=False)
    requisition_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("purchase_requisitions.id"))
    quotation_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("purchase_quotations.id"))
    order_date: Mapped[date] = mapped_column(Date, nullable=False)
    expected_date: Mapped[date | None] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(3), default="AOA", nullable=False)
    exchange_rate: Mapped[Decimal] = mapped_column(DecimalType(18, 6), default=Decimal(1), nullable=False)
    payment_terms_days: Mapped[int] = mapped_column(Integer, default=30, nullable=False)
    gross_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    discount_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_base: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    issued_by: Mapped[str | None] = mapped_column(String(36))
    reason: Mapped[str | None] = mapped_column(String(300))

    lines: Mapped[list["PurchaseOrderLine"]] = relationship(
        back_populates="order", cascade="all, delete-orphan", lazy="selectin"
    )


class PurchaseOrderLine(IdMixin, VersionMixin, Base):
    __tablename__ = "purchase_order_lines"

    order_id: Mapped[str] = mapped_column(String(36), ForeignKey("purchase_orders.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    item_code: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    discount_pct: Mapped[Decimal] = mapped_column(DecimalType(7, 4), default=ZERO, nullable=False)
    tax_code_id: Mapped[str] = mapped_column(String(36), ForeignKey("tax_codes.id"), nullable=False)
    tax_rate: Mapped[Decimal] = mapped_column(DecimalType(7, 4), default=ZERO, nullable=False)
    base_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    qty_received: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    qty_invoiced: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)

    order: Mapped[PurchaseOrder] = relationship(back_populates="lines")


# ---------------------------------------------------------------------------
# Recepção de mercadoria
# ---------------------------------------------------------------------------
class GoodsReceipt(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    __tablename__ = "goods_receipts"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    order_id: Mapped[str] = mapped_column(String(36), ForeignKey("purchase_orders.id"), nullable=False, index=True)
    supplier_id: Mapped[str] = mapped_column(String(36), ForeignKey("suppliers.id"), nullable=False)
    warehouse_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"), nullable=False)
    receipt_date: Mapped[date] = mapped_column(Date, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(300))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[str | None] = mapped_column(String(36))

    lines: Mapped[list["GoodsReceiptLine"]] = relationship(
        back_populates="receipt", cascade="all, delete-orphan", lazy="selectin"
    )


class GoodsReceiptLine(IdMixin, Base):
    __tablename__ = "goods_receipt_lines"

    receipt_id: Mapped[str] = mapped_column(String(36), ForeignKey("goods_receipts.id", ondelete="CASCADE"), index=True)
    order_line_id: Mapped[str] = mapped_column(String(36), ForeignKey("purchase_order_lines.id"), nullable=False)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    unit_cost: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    lots: Mapped[list | None] = mapped_column(JSON(none_as_null=True))

    receipt: Mapped[GoodsReceipt] = relationship(back_populates="lines")


# ---------------------------------------------------------------------------
# Factura de fornecedor
# ---------------------------------------------------------------------------
class PurchaseInvoice(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    __tablename__ = "purchase_invoices"
    __table_args__ = (
        UniqueConstraint("company_id", "supplier_id", "supplier_invoice_number", name="uq_purchase_invoices_supplier_number"),
    )

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    supplier_id: Mapped[str] = mapped_column(String(36), ForeignKey("suppliers.id"), nullable=False, index=True)
    supplier_invoice_number: Mapped[str] = mapped_column(String(60), nullable=False)
    order_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("purchase_orders.id"), index=True)
    invoice_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date | None] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(3), default="AOA", nullable=False)
    exchange_rate: Mapped[Decimal] = mapped_column(DecimalType(18, 6), default=Decimal(1), nullable=False)
    gross_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    discount_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_base: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    validated_by: Mapped[str | None] = mapped_column(String(36))
    reason: Mapped[str | None] = mapped_column(String(300))

    lines: Mapped[list["PurchaseInvoiceLine"]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan", lazy="selectin"
    )


class PurchaseInvoiceLine(IdMixin, Base):
    __tablename__ = "purchase_invoice_lines"

    invoice_id: Mapped[str] = mapped_column(String(36), ForeignKey("purchase_invoices.id", ondelete="CASCADE"), index=True)
    order_line_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("purchase_order_lines.id"))
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    item_code: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    discount_pct: Mapped[Decimal] = mapped_column(DecimalType(7, 4), default=ZERO, nullable=False)
    tax_code_id: Mapped[str] = mapped_column(String(36), ForeignKey("tax_codes.id"), nullable=False)
    tax_rate: Mapped[Decimal] = mapped_column(DecimalType(7, 4), default=ZERO, nullable=False)
    base_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)

    invoice: Mapped[PurchaseInvoice] = relationship(back_populates="lines")


class PurchaseReturn(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Devolução de mercadoria a fornecedor (§7, Fase 3b). draft → confirmed (sai do stock e
    gera nota de devolução/crédito ao fornecedor nas Contas Correntes) / cancelled."""

    __tablename__ = "purchase_returns"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    supplier_id: Mapped[str] = mapped_column(String(36), ForeignKey("suppliers.id"), nullable=False, index=True)
    warehouse_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"), nullable=False, index=True)
    invoice_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("purchase_invoices.id"), index=True)
    return_date: Mapped[date] = mapped_column(Date, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="AOA", nullable=False)
    tax_base: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(300))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[str | None] = mapped_column(String(36))
    stock_movement_id: Mapped[str | None] = mapped_column(String(36))

    lines: Mapped[list["PurchaseReturnLine"]] = relationship(
        back_populates="purchase_return", cascade="all, delete-orphan", lazy="selectin"
    )


class PurchaseReturnLine(IdMixin, Base):
    __tablename__ = "purchase_return_lines"

    return_id: Mapped[str] = mapped_column(String(36), ForeignKey("purchase_returns.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    item_code: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    tax_code_id: Mapped[str] = mapped_column(String(36), ForeignKey("tax_codes.id"), nullable=False)
    tax_rate: Mapped[Decimal] = mapped_column(DecimalType(7, 4), default=ZERO, nullable=False)
    base_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    line_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    lots: Mapped[list | None] = mapped_column(JSON(none_as_null=True))

    purchase_return: Mapped[PurchaseReturn] = relationship(back_populates="lines")
