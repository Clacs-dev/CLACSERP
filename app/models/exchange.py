"""Taxas de câmbio (multimoeda, doc. mestre §2.3, §13.1).

Cada taxa converte uma moeda estrangeira para a **moeda base da empresa** (`Company.base_currency`)
numa data: `rate` = valor de 1 unidade de `currency` expresso em moeda base. A conversão de um
documento usa a taxa mais recente com data ≤ data do documento (ver services/exchange.py).
"""

from datetime import date
from decimal import Decimal

from sqlalchemy import Date, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin


class ExchangeRate(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "exchange_rates"
    __table_args__ = (
        UniqueConstraint("company_id", "currency", "rate_date", name="uq_exchange_rates_currency_date"),
    )

    currency: Mapped[str] = mapped_column(String(3), nullable=False, index=True)       # moeda estrangeira (ISO 4217)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)              # moeda base no momento do registo
    rate_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    rate: Mapped[Decimal] = mapped_column(DecimalType(18, 6), nullable=False)          # 1 `currency` = `rate` em base
    source: Mapped[str | None] = mapped_column(String(60))                             # ex.: BNA, manual, contrato
    notes: Mapped[str | None] = mapped_column(String(200))
