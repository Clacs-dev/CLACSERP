"""Chaves de idempotência (doc. mestre §13.3, §14.1).

Guardam a resposta de um POST feito com o cabeçalho `Idempotency-Key`. Se o mesmo pedido for repetido
(rede, duplo-clique, retry do cliente), devolve-se a resposta guardada em vez de reexecutar — evitando
movimentos financeiros ou de stock duplicados.
"""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, utcnow


class IdempotencyKey(IdMixin, Base):
    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String(200), unique=True, nullable=False, index=True)
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    path: Mapped[str] = mapped_column(String(300), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response_body: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
