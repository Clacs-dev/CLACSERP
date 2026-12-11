"""Documentos de venda (doc. mestre §4). Cabeçalho + linhas; totais calculados no servidor."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin

ZERO = Decimal(0)


class SalesDocument(IdMixin, TimestampMixin, CompanyMixin, Base):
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

    gross_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    discount_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_base: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    tax_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    # Retenção na fonte retida pelo cliente; valor líquido a receber = total − retenção (§4.2).
    retention_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    net_total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)

    submitted_by: Mapped[str | None] = mapped_column(String(36))
    approved_by: Mapped[str | None] = mapped_column(String(36))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[str | None] = mapped_column(String(36))

    lines: Mapped[list["SalesDocumentLine"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="SalesDocumentLine.line_no"
    )


class SalesDocumentLine(IdMixin, Base):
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
    cost_amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)

    # Rastreio de conversões (entregas e facturação parciais, §4.5)
    source_line_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("sales_document_lines.id"))
    qty_converted: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    qty_delivered: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    qty_invoiced: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    qty_credited: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
