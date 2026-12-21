"""Modelos de Inventários (doc. mestre §8, Fase 2).

MVP: armazéns, existências por armazém (físico/reservado), movimentos (entrada/saída/ajuste),
reservas e transferências entre armazéns com trânsito. Valorização por custo médio ponderado
(o `avg_cost` vive no saldo). Lotes, números de série, FIFO e inventário físico ficam para a Fase 2b.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin, VersionMixin

ZERO = Decimal(0)


class Warehouse(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Armazém (ou local de stock). `is_transit` marca o armazém virtual de trânsito das transferências."""

    __tablename__ = "inventory_warehouses"
    __table_args__ = (UniqueConstraint("company_id", "code", name="uq_inventory_warehouses_company_code"),)

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_transit: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


class StockBalance(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Saldo de um artigo num armazém. `quantity` é o físico; `reserved` o comprometido.
    Disponível = quantity − reserved. `avg_cost` é o custo médio ponderado."""

    __tablename__ = "inventory_balances"
    __table_args__ = (
        UniqueConstraint("company_id", "warehouse_id", "item_id", name="uq_inventory_balances_wh_item"),
    )

    warehouse_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"), nullable=False, index=True)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    reserved: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    avg_cost: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)


class StockMovement(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Movimento de stock num armazém (cabeçalho). Tipos: in, out, adjustment, transfer_out, transfer_in.
    Estados: draft, confirmed, cancelled. Só os confirmados afectam os saldos."""

    __tablename__ = "inventory_movements"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    movement_type: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    warehouse_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"), nullable=False, index=True)
    movement_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(300))
    source_type: Mapped[str] = mapped_column(String(20), default="manual", nullable=False)  # manual, sales, transfer
    source_document_id: Mapped[str | None] = mapped_column(String(36), index=True)
    source_ref: Mapped[str | None] = mapped_column(String(60))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_by: Mapped[str | None] = mapped_column(String(36))

    lines: Mapped[list["StockMovementLine"]] = relationship(
        back_populates="movement", cascade="all, delete-orphan", lazy="selectin"
    )


class StockMovementLine(IdMixin, Base):
    __tablename__ = "inventory_movement_lines"

    movement_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_movements.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    direction: Mapped[int] = mapped_column(Integer, nullable=False)  # +1 entrada, -1 saída
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    unit_cost: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)

    movement: Mapped[StockMovement] = relationship(back_populates="lines")


class StockReservation(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Reserva de stock (compromete sem reduzir o físico). Criada ao emitir a encomenda de cliente."""

    __tablename__ = "inventory_reservations"

    warehouse_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"), nullable=False, index=True)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)  # active, satisfied, released
    source_document_id: Mapped[str | None] = mapped_column(String(36), index=True)
    source_line_id: Mapped[str | None] = mapped_column(String(36))
    source_ref: Mapped[str | None] = mapped_column(String(60))


class StockTransfer(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Transferência entre armazéns. Fluxo: draft → in_transit (expedida) → received (recebida) / cancelled.
    Ao expedir, o stock sai da origem para o armazém de trânsito; ao receber, entra no destino."""

    __tablename__ = "inventory_transfers"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    source_warehouse_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"), nullable=False)
    dest_warehouse_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    transfer_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(300))
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    lines: Mapped[list["StockTransferLine"]] = relationship(
        back_populates="transfer", cascade="all, delete-orphan", lazy="selectin"
    )


class StockTransferLine(IdMixin, Base):
    __tablename__ = "inventory_transfer_lines"

    transfer_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_transfers.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    quantity: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    unit_cost: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)

    transfer: Mapped[StockTransfer] = relationship(back_populates="lines")


class PhysicalCount(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Sessão de inventário físico. draft → approved (gera o acerto) / cancelled.
    A contagem não altera o saldo; só a aprovação gera o movimento de ajuste (§8.4/§8.7)."""

    __tablename__ = "inventory_physical_counts"

    number: Mapped[int | None] = mapped_column(Integer)
    doc_number: Mapped[str | None] = mapped_column(String(40))
    warehouse_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_warehouses.id"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    count_date: Mapped[date] = mapped_column(Date, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(300))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[str | None] = mapped_column(String(36))
    adjustment_movement_id: Mapped[str | None] = mapped_column(String(36))

    lines: Mapped[list["PhysicalCountLine"]] = relationship(
        back_populates="count", cascade="all, delete-orphan", lazy="selectin"
    )


class PhysicalCountLine(IdMixin, Base):
    __tablename__ = "inventory_count_lines"

    count_id: Mapped[str] = mapped_column(String(36), ForeignKey("inventory_physical_counts.id", ondelete="CASCADE"), index=True)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"), nullable=False, index=True)
    system_qty: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    counted_qty: Mapped[Decimal | None] = mapped_column(DecimalType(18, 4))
    counted_by: Mapped[str | None] = mapped_column(String(36))  # quem registou: não pode aprovar o acerto
    difference: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)

    count: Mapped[PhysicalCount] = relationship(back_populates="lines")
