from typing import Literal

from pydantic import BaseModel, Field


class ShareCreateIn(BaseModel):
    visibility: Literal["public", "restricted"] = "public"
    # Validade do link em horas (omisso = sem expiração). Ex.: 72 = 3 dias.
    expires_in_hours: int | None = Field(default=None, ge=1, le=8760)
    emails: list[str] = Field(default_factory=list)
    note: str | None = Field(default=None, max_length=300)
    send: bool = True


class RequestAccessIn(BaseModel):
    email: str = Field(..., max_length=200)
