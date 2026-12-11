"""Registo de moedas da empresa (código, casas decimais, estado).

Usado pelo câmbio para validar moedas e para arredondar montantes com as casas decimais corretas
(ex.: AOA/USD/EUR = 2, JPY = 0, KWD = 3).
"""

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Currency


def _norm(code: str | None) -> str:
    return (code or "").strip().upper()


def get_active(db: Session, company_id: str, code: str) -> Currency | None:
    return db.scalar(select(Currency).where(
        Currency.company_id == company_id, Currency.code == _norm(code), Currency.status == "active"))


def decimal_places(db: Session, company_id: str, code: str, fallback: int = 2) -> int:
    dp = db.scalar(select(Currency.decimal_places).where(
        Currency.company_id == company_id, Currency.code == _norm(code)))
    return dp if dp is not None else fallback


def quantum(places: int) -> Decimal:
    """Unidade de arredondamento para `places` casas (ex.: 2 → 0.01, 0 → 1)."""
    return Decimal(1).scaleb(-places)
