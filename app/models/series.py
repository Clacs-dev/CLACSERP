from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CompanyMixin, IdMixin, TimestampMixin


class DocumentSeries(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Série documental: numeração por empresa, exercício e tipo documental (§2.2).

    `fiscal_year` é o ano (retrocompatível) e `fiscal_year_id` liga a série ao **exercício concreto**
    (`FiscalYear`), quando este existe: a numeração é recusada se o exercício estiver fechado.
    """

    __tablename__ = "document_series"
    __table_args__ = (
        UniqueConstraint("company_id", "doc_type", "code", "fiscal_year"),
        CheckConstraint("status IN ('open','closed')", name="status"),
        CheckConstraint("next_number >= 1", name="next_number"),
    )

    doc_type: Mapped[str] = mapped_column(String(10), nullable=False)
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    description: Mapped[str | None] = mapped_column(String(200))
    fiscal_year: Mapped[int] = mapped_column(Integer, nullable=False)
    fiscal_year_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("fiscal_years.id"), index=True)
    next_number: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    status: Mapped[str] = mapped_column(String(10), default="open", nullable=False)
