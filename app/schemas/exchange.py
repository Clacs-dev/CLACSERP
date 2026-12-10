from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field

from app.schemas.common import ORMModel


class RateIn(BaseModel):
    currency: str = Field(min_length=3, max_length=3, description="Moeda estrangeira (ISO 4217, ex.: USD, EUR)")
    rate: Decimal = Field(gt=0, max_digits=18, decimal_places=6, description="1 unidade de `currency` em moeda base")
    rate_date: date | None = Field(default=None, description="Data da taxa (por defeito, hoje)")
    source: str | None = Field(default=None, max_length=60)
    notes: str | None = Field(default=None, max_length=200)


class RateOut(ORMModel):
    id: str
    currency: str
    base_currency: str
    rate_date: date
    rate: Decimal
    source: str | None
    notes: str | None


class ConversionOut(BaseModel):
    amount: Decimal
    currency: str
    base_currency: str
    on_date: date
    rate: Decimal
    amount_base: Decimal
