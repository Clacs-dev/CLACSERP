"""Documentos de venda (doc. mestre §4). Cabeçalho + linhas; totais calculados no servidor."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin, VersionMixin

ZERO = Decimal(0)


class SalesDocument(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    __tablename__ = "sales_documents"
    __table_args__ = (
        UniqueConstraint("series_id", "number"),
        Index("ix_sales_documents_company_type_date", "company_id", "doc_type", "issue_date"),
    )

    doc_type: Mapped[str] = mapped_column(String(10), nullable=False)
    series_id: Mapped[str] = mapped_column(String(36), ForeignKey("document_series.id"), nullable=False)
    number: Mapped[int | None] = mapped_column(Integer)  # atribuído na emissão
    doc_number: Mapped[str | None] = mapped_column(String(50), index=True)
    status: Mapped[str] = mapped_column(String(30), default="draft", nullable=False)

    issue_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date | None] = mapped_column(Date)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    issued_by: Mapped[str | None] = mapped_column(String(36))

    # Cliente + cópia dos dados fiscais no momento da emissão (o documento não muda se o cliente mudar).
    customer_id: Mapped[str] = mapped_column(String(36), ForeignKey("customers.id"), nullable=False, index=True)
    customer_name: Mapped[str] = mapped_column(String(200), nullable=False)
    customer_nif: Mapped[str | None] = mapped_column(String(30))
    customer_address: Mapped[str | None] = mapped_column(String(400))
    delivery_address: Mapped[str | None] = mapped_column(String(400))

    salesperson_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("salespersons.id"))
    price_list_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("price_lists.id"))
    # Armazém de onde o stock é reservado/expedido; omisso = armazém por omissão da empresa (§4.2).
    warehouse_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"))
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    exchange_rate: Mapped[Decimal] = mapped_column(DecimalType(18, 6), default=Decimal(1), nullable=False)
    payment_terms_days: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    source_document_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("sales_documents.id"))
    # Dimensões analíticas (§4.2); guarda-se também o código para o razão e relatórios.
    cost_center_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("cost_centers.id"))
    cost_center_code: Mapped[str | None] = mapped_column(String(30))
    project_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("projects.id"))
    project_code: Mapped[str | None] = mapped_column(String(30))
    reason: Mapped[str | None] = mapped_column(String(300))  # obrigatório em NC/ND e anulações
    notes: Mapped[str | None] = mapped_column(String(1000))
    # Propostas (§4.4): prazo de validade e momento de envio ao cliente.
    valid_until: Mapped[date | None] = mapped_column(Date)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    gross_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    discount_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_base: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    # Retenção na fonte retida pelo cliente; valor líquido a receber = total − retenção (§4.2).
    retention_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    net_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)

    # Assinatura fiscal SAF-T (AO): cadeia de Hash por série, fixada na emissão (§ facturação / DP 312/2018).
    hash: Mapped[str | None] = mapped_column(String(172))
    hash_control: Mapped[str | None] = mapped_column(String(70))
    # Nº de impressões do documento fiscal. A 1.ª é o original; as seguintes levam a
    # menção «2.ª via, em conformidade com o original» (DP 292/18, art. 8.º, n.º 5).
    print_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0")

    submitted_by: Mapped[str | None] = mapped_column(String(36))
    approved_by: Mapped[str | None] = mapped_column(String(36))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[str | None] = mapped_column(String(36))

    lines: Mapped[list["SalesDocumentLine"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="SalesDocumentLine.line_no"
    )


class SalesDocumentLine(IdMixin, VersionMixin, Base):
    __tablename__ = "sales_document_lines"
    __table_args__ = (UniqueConstraint("document_id", "line_no"),)

    document_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("sales_documents.id", ondelete="CASCADE"), index=True
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    item_code: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str] = mapped_column(String(300), nullable=False)
    is_service: Mapped[bool] = mapped_column(default=False, nullable=False)
    unit_code: Mapped[str] = mapped_column(String(10), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    discount_pct: Mapped[Decimal] = mapped_column(DecimalType(7, 4), default=ZERO, nullable=False)

    tax_code_id: Mapped[str] = mapped_column(String(36), ForeignKey("tax_codes.id"), nullable=False)
    tax_code: Mapped[str] = mapped_column(String(20), nullable=False)
    tax_rate: Mapped[Decimal] = mapped_column(DecimalType(7, 4), nullable=False)
    exemption_code: Mapped[str | None] = mapped_column(String(10))
    exemption_reason: Mapped[str | None] = mapped_column(String(300))

    gross_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    discount_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    base_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    line_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    # Retenção na fonte (§4.2) e custo da mercadoria vendida (CMP, §4.7) para a margem.
    retention_rate: Mapped[Decimal] = mapped_column(DecimalType(7, 4), default=ZERO, nullable=False)
    retention_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    retention_tax_type: Mapped[str | None] = mapped_column(String(3))
    cost_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)

    # Rastreio de conversões (entregas e facturação parciais, §4.5)
    source_line_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("sales_document_lines.id"))
    qty_converted: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    qty_delivered: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    qty_invoiced: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    qty_credited: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    # Guia de remessa: lotes/números de série a expedir e, depois de emitida, os expedidos.
    lots: Mapped[list | None] = mapped_column(JSON(none_as_null=True))


class CustomerReturn(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Devolução de cliente (§4.4): Solicitada→Aprovada→Recebida→Inspeccionada→Creditada.
    O stock entra na inspecção (só as quantidades aceites); o crédito gera a nota de crédito."""

    __tablename__ = "sales_returns"
    __table_args__ = (UniqueConstraint("series_id", "number"),)

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(50), index=True)
    series_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("document_series.id"))
    status: Mapped[str] = mapped_column(String(30), default="requested", nullable=False)

    source_document_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("sales_documents.id"), nullable=False, index=True
    )
    customer_id: Mapped[str] = mapped_column(String(36), ForeignKey("customers.id"), nullable=False, index=True)
    customer_name: Mapped[str] = mapped_column(String(200), nullable=False)
    warehouse_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"))
    credit_note_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("sales_documents.id"))

    reason: Mapped[str] = mapped_column(String(300), nullable=False)
    notes: Mapped[str | None] = mapped_column(String(1000))

    request_date: Mapped[date] = mapped_column(Date, nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    inspected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    lines: Mapped[list["CustomerReturnLine"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="CustomerReturnLine.line_no"
    )


class CustomerReturnLine(IdMixin, Base):
    __tablename__ = "sales_return_lines"
    __table_args__ = (UniqueConstraint("return_id", "line_no"),)

    return_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("sales_returns.id", ondelete="CASCADE"), index=True
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # Linha da factura de origem (para gerar a nota de crédito parcial).
    source_line_id: Mapped[str] = mapped_column(String(36), ForeignKey("sales_document_lines.id"), nullable=False)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False)
    item_code: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str] = mapped_column(String(300), nullable=False)
    is_service: Mapped[bool] = mapped_column(default=False, nullable=False)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)        # devolvida
    accepted_quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)  # inspecção
    unit_cost: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)  # custo da entrada
