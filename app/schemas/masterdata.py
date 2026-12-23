from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, EmailStr, Field, model_validator

from app.schemas.common import ORMModel

Code = Annotated[str, Field(min_length=1, max_length=30, pattern=r"^[A-Za-z0-9_.\-]+$")]
Currency = Annotated[str, Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")]
Status = Literal["active", "inactive", "blocked"]
Pct = Annotated[Decimal, Field(ge=0, le=100, max_digits=7, decimal_places=4)]
Price = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=4)]


# ---------- Impostos ----------
class TaxCodeIn(BaseModel):
    code: Code
    name: str = Field(min_length=2, max_length=100)
    tax_type: str = Field(default="IVA", max_length=10)
    rate: Pct
    exemption_code: str | None = Field(default=None, max_length=10)
    exemption_reason: str | None = Field(default=None, max_length=300)
    status: Literal["active", "inactive"] = "active"

    @model_validator(mode="after")
    def _exemption(self):
        if self.rate == 0 and not (self.exemption_code and self.exemption_reason):
            raise ValueError("Taxa 0% exige código e motivo de isenção.")
        return self


class TaxCodeOut(ORMModel):
    id: str
    code: str
    name: str
    tax_type: str
    rate: Decimal
    exemption_code: str | None
    exemption_reason: str | None
    status: str


# ---------- Unidades e categorias ----------
class UnitIn(BaseModel):
    code: Annotated[str, Field(min_length=1, max_length=10, pattern=r"^[A-Za-z0-9]+$")]
    name: str = Field(min_length=1, max_length=50)
    decimals: int = Field(default=0, ge=0, le=4)
    status: Literal["active", "inactive"] = "active"


class UnitOut(ORMModel):
    id: str
    code: str
    name: str
    decimals: int
    status: str


# ---------- Moedas ----------
class CurrencyIn(BaseModel):
    code: Currency  # ISO 4217, 3 letras maiúsculas
    name: str = Field(min_length=1, max_length=80)
    symbol: str | None = Field(default=None, max_length=8)
    decimal_places: int = Field(default=2, ge=0, le=4)
    status: Literal["active", "inactive"] = "active"


class CurrencyOut(ORMModel):
    id: str
    code: str
    name: str
    symbol: str | None
    decimal_places: int
    status: str


class CategoryIn(BaseModel):
    code: Code
    name: str = Field(min_length=1, max_length=100)
    parent_id: str | None = None
    status: Literal["active", "inactive"] = "active"


class CategoryOut(ORMModel):
    id: str
    code: str
    name: str
    parent_id: str | None
    status: str


# ---------- Centros de custo e projectos (dimensões analíticas, §4.2) ----------
class CostCenterIn(BaseModel):
    code: Code
    name: str = Field(min_length=1, max_length=200)
    status: Literal["active", "inactive"] = "active"


class CostCenterOut(ORMModel):
    id: str
    code: str
    name: str
    status: str


class ProjectIn(BaseModel):
    code: Code
    name: str = Field(min_length=1, max_length=200)
    status: Literal["active", "inactive"] = "active"


class ProjectOut(ORMModel):
    id: str
    code: str
    name: str
    status: str


# ---------- Artigos ----------
ItemType = Literal["merchandise", "raw_material", "finished_product", "consumable", "asset", "service"]


Tracking = Literal["none", "lot", "serial"]
RetentionTaxType = Literal["IRT", "II", "IS", "IVA", "IPU", "IAC", "OU"]  # códigos do SAF-T (AO)
AlertDays = Annotated[int, Field(ge=0, le=3650)]


class ItemIn(BaseModel):
    code: Annotated[str, Field(min_length=1, max_length=50, pattern=r"^[A-Za-z0-9_.\-/]+$")]
    description: str = Field(min_length=1, max_length=200)
    item_type: ItemType = "merchandise"
    category_id: str | None = None
    unit_id: str
    tax_code_id: str
    sale_price: Price = Decimal(0)
    retention_rate: Annotated[Decimal, Field(ge=0, le=100, max_digits=7, decimal_places=4)] = Decimal(0)
    retention_tax_type: RetentionTaxType | None = Field(default=None, description="Imposto retido; omitido: II (Imposto Industrial)")
    barcode: str | None = Field(default=None, max_length=50)
    manufacturer_ref: str | None = Field(default=None, max_length=50)
    status: Status = "active"
    tracking: Tracking = "none"
    expiry_control: bool = Field(default=False, description="Exige validade em cada lote")
    expiry_alert_days: AlertDays = Field(default=30, description="Dias de antecedência do aviso de validade")


class ItemUpdate(BaseModel):
    description: str | None = Field(default=None, min_length=1, max_length=200)
    category_id: str | None = None
    unit_id: str | None = None
    tax_code_id: str | None = None
    sale_price: Price | None = None
    retention_rate: Annotated[Decimal, Field(ge=0, le=100, max_digits=7, decimal_places=4)] | None = None
    retention_tax_type: RetentionTaxType | None = None
    barcode: str | None = Field(default=None, max_length=50)
    manufacturer_ref: str | None = Field(default=None, max_length=50)
    status: Status | None = None
    tracking: Tracking | None = None
    expiry_control: bool | None = None
    expiry_alert_days: AlertDays | None = None


class ItemOut(ORMModel):
    id: str
    code: str
    description: str
    item_type: str
    category_id: str | None
    unit_id: str
    unit_code: str
    tax_code_id: str
    tax_code: str
    tax_rate: Decimal
    sale_price: Decimal
    retention_rate: Decimal
    retention_tax_type: str | None
    barcode: str | None
    manufacturer_ref: str | None
    status: str
    tracking: str
    expiry_control: bool
    expiry_alert_days: int
    updated_at: datetime

    @classmethod
    def build(cls, item) -> "ItemOut":
        return cls(
            **{k: getattr(item, k) for k in cls.model_fields if k not in ("unit_code", "tax_code", "tax_rate")},
            unit_code=item.unit.code,
            tax_code=item.tax_code.code,
            tax_rate=item.tax_code.rate,
        )


# ---------- Vendedores ----------
class SalespersonIn(BaseModel):
    code: Code
    name: str = Field(min_length=2, max_length=200)
    user_id: str | None = None
    email: EmailStr | None = None
    status: Literal["active", "inactive"] = "active"


class SalespersonOut(ORMModel):
    id: str
    code: str
    name: str
    user_id: str | None
    email: str | None
    status: str


# ---------- Listas de preços ----------
class PriceListLineIn(BaseModel):
    item_id: str
    price: Price
    discount_pct: Pct = Decimal(0)


class PriceListIn(BaseModel):
    code: Code
    name: str = Field(min_length=1, max_length=100)
    currency: Currency = "AOA"
    status: Literal["active", "inactive"] = "active"
    prices: list[PriceListLineIn] = []


class PriceListLineOut(ORMModel):
    item_id: str
    price: Decimal
    discount_pct: Decimal


class PriceListOut(ORMModel):
    id: str
    code: str
    name: str
    currency: str
    status: str
    prices: list[PriceListLineOut]


# ---------- Clientes ----------
class ContactIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    role: str | None = Field(default=None, max_length=100)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=50)


class ContactOut(ORMModel, ContactIn):
    id: str
    email: str | None


class AddressIn(BaseModel):
    label: str = Field(min_length=1, max_length=100)
    address: str = Field(min_length=1, max_length=300)
    city: str | None = Field(default=None, max_length=100)
    country: str = Field(default="AO", min_length=2, max_length=2)


class AddressOut(ORMModel, AddressIn):
    id: str


class CustomerFields(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    nif: str | None = Field(default=None, max_length=30)
    address: str | None = Field(default=None, max_length=300)
    city: str | None = Field(default=None, max_length=100)
    country: str = Field(default="AO", min_length=2, max_length=2)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=50)
    currency: Currency = "AOA"
    payment_terms_days: int = Field(default=0, ge=0, le=365)
    credit_limit: Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)] = Decimal(0)
    price_list_id: str | None = None
    salesperson_id: str | None = None
    notes: str | None = Field(default=None, max_length=1000)
    status: Status = "active"
    contacts: list[ContactIn] = []
    addresses: list[AddressIn] = []


class CustomerIn(CustomerFields):
    code: Code


class CustomerUpdate(BaseModel):
    """Campos omitidos não mudam. contacts/addresses, se enviados, substituem a lista."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    nif: str | None = Field(default=None, max_length=30)
    address: str | None = Field(default=None, max_length=300)
    city: str | None = Field(default=None, max_length=100)
    country: str | None = Field(default=None, min_length=2, max_length=2)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=50)
    currency: Currency | None = None
    payment_terms_days: int | None = Field(default=None, ge=0, le=365)
    credit_limit: Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)] | None = None
    price_list_id: str | None = None
    salesperson_id: str | None = None
    notes: str | None = Field(default=None, max_length=1000)
    status: Status | None = None
    contacts: list[ContactIn] | None = None
    addresses: list[AddressIn] | None = None


class CustomerOut(ORMModel, CustomerFields):
    id: str
    code: str
    email: str | None
    contacts: list[ContactOut]
    addresses: list[AddressOut]
    created_at: datetime
    updated_at: datetime


class CustomerListOut(ORMModel):
    id: str
    code: str
    name: str
    nif: str | None
    city: str | None
    phone: str | None
    email: str | None
    status: str
