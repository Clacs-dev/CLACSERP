"""Cadastros mestres partilhados (doc. mestre §13.2)."""

from decimal import Decimal

from sqlalchemy import CheckConstraint, ForeignKey, Integer, String, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin


class Currency(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Moeda da empresa (ISO 4217). `decimal_places` define o arredondamento dos montantes nessa moeda
    (ex.: AOA/USD/EUR = 2, JPY = 0, KWD = 3). A moeda base da empresa é `Company.base_currency`."""

    __tablename__ = "currencies"
    __table_args__ = (
        UniqueConstraint("company_id", "code"),
        CheckConstraint("decimal_places BETWEEN 0 AND 4", name="decimal_places"),
    )

    code: Mapped[str] = mapped_column(String(3), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    symbol: Mapped[str | None] = mapped_column(String(8))
    decimal_places: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)  # active | inactive


class TaxCode(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Código de imposto. Taxa 0 exige código e motivo de isenção. Sujeito a validação fiscal (§18.2)."""

    __tablename__ = "tax_codes"
    __table_args__ = (UniqueConstraint("company_id", "code"),)

    code: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    tax_type: Mapped[str] = mapped_column(String(10), default="IVA", nullable=False)
    rate: Mapped[Decimal] = mapped_column(DecimalType(7, 4), nullable=False)
    exemption_code: Mapped[str | None] = mapped_column(String(10))
    exemption_reason: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


class Unit(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "units"
    __table_args__ = (
        UniqueConstraint("company_id", "code"),
        CheckConstraint("decimals BETWEEN 0 AND 4", name="decimals"),
    )

    code: Mapped[str] = mapped_column(String(10), nullable=False)
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    decimals: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


class ItemCategory(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "item_categories"
    __table_args__ = (UniqueConstraint("company_id", "code"),)

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    parent_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("item_categories.id"))
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


ITEM_TYPES = ("merchandise", "raw_material", "finished_product", "consumable", "asset", "service")


class Item(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Artigo ou serviço (§8.2). `tracking` e `expiry_control` definem a gestão por lote, série e validade."""

    __tablename__ = "items"
    __table_args__ = (
        UniqueConstraint("company_id", "code"),
        CheckConstraint(f"item_type IN {ITEM_TYPES}", name="item_type"),
        CheckConstraint("status IN ('active','inactive','blocked')", name="status"),
    )

    code: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False)
    item_type: Mapped[str] = mapped_column(String(20), default="merchandise", nullable=False)
    category_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("item_categories.id"))
    unit_id: Mapped[str] = mapped_column(String(36), ForeignKey("units.id"), nullable=False)
    tax_code_id: Mapped[str] = mapped_column(String(36), ForeignKey("tax_codes.id"), nullable=False)
    sale_price: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=Decimal(0), nullable=False)
    # Retenção na fonte (%) aplicada à base nas vendas (ex.: serviços). 0 = sem retenção.
    # TAXA A VALIDAR com especialista fiscal (§18.2).
    retention_rate: Mapped[Decimal] = mapped_column(DecimalType(7, 4), default=Decimal(0), nullable=False)
    # Imposto retido, com os códigos do SAF-T (II, IRT, IPU...). Vazio = Imposto Industrial na exportação.
    retention_tax_type: Mapped[str | None] = mapped_column(String(3))
    barcode: Mapped[str | None] = mapped_column(String(50), index=True)
    manufacturer_ref: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)
    # Rastreio: none, lot (lote) ou serial (número de série). Só muda com stock zero (ver services/lots.py).
    tracking: Mapped[str] = mapped_column(String(10), default="none", server_default="none", nullable=False)
    expiry_control: Mapped[bool] = mapped_column(default=False, server_default=false(), nullable=False)
    expiry_alert_days: Mapped[int] = mapped_column(default=30, server_default="30", nullable=False)

    unit: Mapped[Unit] = relationship(lazy="joined")
    tax_code: Mapped[TaxCode] = relationship(lazy="joined")

    @property
    def is_service(self) -> bool:
        return self.item_type == "service"


class Salesperson(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "salespersons"
    __table_args__ = (UniqueConstraint("company_id", "code"),)

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("users.id"))
    email: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


class CostCenter(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Centro de custo (§4.2): dimensão analítica dos documentos e lançamentos."""

    __tablename__ = "cost_centers"
    __table_args__ = (UniqueConstraint("company_id", "code"),)

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


class Project(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Projecto (§4.2): dimensão analítica dos documentos."""

    __tablename__ = "projects"
    __table_args__ = (UniqueConstraint("company_id", "code"),)

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


class PriceList(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "price_lists"
    __table_args__ = (UniqueConstraint("company_id", "code"),)

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)

    prices: Mapped[list["PriceListItem"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="PriceListItem.item_id"
    )


class PriceListItem(IdMixin, Base):
    __tablename__ = "price_list_items"
    __table_args__ = (UniqueConstraint("price_list_id", "item_id"),)

    price_list_id: Mapped[str] = mapped_column(String(36), ForeignKey("price_lists.id", ondelete="CASCADE"))
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("items.id"))
    price: Mapped[Decimal] = mapped_column(DecimalType(18, 4), nullable=False)
    discount_pct: Mapped[Decimal] = mapped_column(DecimalType(7, 4), default=Decimal(0), nullable=False)


class Customer(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "customers"
    __table_args__ = (
        UniqueConstraint("company_id", "code"),
        CheckConstraint("status IN ('active','inactive','blocked')", name="status"),
    )

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    nif: Mapped[str | None] = mapped_column(String(30), index=True)
    # Morada fiscal
    address: Mapped[str | None] = mapped_column(String(300))
    city: Mapped[str | None] = mapped_column(String(100))
    country: Mapped[str] = mapped_column(String(2), default="AO", nullable=False)
    email: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(50))
    # Condições comerciais
    currency: Mapped[str] = mapped_column(String(3), default="AOA", nullable=False)
    payment_terms_days: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    credit_limit: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=Decimal(0), nullable=False)
    price_list_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("price_lists.id"))
    salesperson_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("salespersons.id"))
    notes: Mapped[str | None] = mapped_column(String(1000))
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)

    contacts: Mapped[list["CustomerContact"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="CustomerContact.name"
    )
    addresses: Mapped[list["CustomerAddress"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="CustomerAddress.label"
    )


class CustomerContact(IdMixin, Base):
    __tablename__ = "customer_contacts"

    customer_id: Mapped[str] = mapped_column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    role: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(50))


class CustomerAddress(IdMixin, Base):
    """Moradas de entrega."""

    __tablename__ = "customer_addresses"

    customer_id: Mapped[str] = mapped_column(String(36), ForeignKey("customers.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    address: Mapped[str] = mapped_column(String(300), nullable=False)
    city: Mapped[str | None] = mapped_column(String(100))
    country: Mapped[str] = mapped_column(String(2), default="AO", nullable=False)
