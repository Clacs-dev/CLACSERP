from datetime import date
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, Field

LotCode = Annotated[str, Field(min_length=1, max_length=60, pattern=r"^\S(.*\S)?$")]


class LotIn(BaseModel):
    """Lote ou número de série de uma linha. A validade só é precisa quando o lote entra pela primeira vez."""

    code: LotCode
    quantity: Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=4)] = Decimal(1)
    expiry_date: date | None = None
    manufactured_on: date | None = None


class LotOut(BaseModel):
    code: str
    quantity: Decimal
    expiry_date: date | None = None
    manufactured_on: date | None = None
