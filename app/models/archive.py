"""Arquivo digital de documentos fiscais e links públicos de validação.

`DocumentArchive`: cópia imutável (PDF) de cada documento fiscal emitido, organizada por
ano/mês, com `sha256` do conteúdo e o `fiscal_hash` da assinatura SAF-T (integridade —
DP 71/23, art. 26.º/27.º).

`DocumentShare` + `DocumentShareRecipient`: link público para consultar/validar um documento,
com expiração e controlo de acesso (público = qualquer um com o link; restrito = lista de
emails, cada um com o seu link pessoal).
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Integer, LargeBinary, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin


class DocumentArchive(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "document_archives"
    __table_args__ = (
        UniqueConstraint("company_id", "kind", "source_id", name="uq_document_archives_source"),
    )

    # module: VENDAS (facturas/recibos de cliente) | COMPRAS (facturas/pagamentos de fornecedor).
    module: Mapped[str] = mapped_column(String(12), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(12), nullable=False, index=True)  # sales | purchase | receipt | payment
    source_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    doc_type: Mapped[str] = mapped_column(String(10), nullable=False)
    doc_number: Mapped[str] = mapped_column(String(50), nullable=False, index=True)

    party_id: Mapped[str | None] = mapped_column(String(36))
    party_name: Mapped[str | None] = mapped_column(String(200))
    party_nif: Mapped[str | None] = mapped_column(String(30))

    issue_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    year: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    month: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="AOA")
    total: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False, default=Decimal(0))

    filename: Mapped[str] = mapped_column(String(120), nullable=False)
    content_type: Mapped[str] = mapped_column(String(60), nullable=False, default="application/pdf")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Assinatura fiscal SAF-T do documento (cadeia de Hash), quando aplicável.
    fiscal_hash: Mapped[str | None] = mapped_column(String(172))

    storage_backend: Mapped[str] = mapped_column(String(12), nullable=False, default="db")
    storage_key: Mapped[str] = mapped_column(String(300), nullable=False)
    content: Mapped[bytes | None] = mapped_column(LargeBinary)  # usado no backend "db"

    shares: Mapped[list["DocumentShare"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", back_populates="archive"
    )


class DocumentShare(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "document_shares"

    archive_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("document_archives.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    visibility: Mapped[str] = mapped_column(String(12), nullable=False, default="public")  # public | restricted
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String(300))
    view_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_viewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    archive: Mapped[DocumentArchive] = relationship(back_populates="shares")
    recipients: Mapped[list["DocumentShareRecipient"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", back_populates="share"
    )


class DocumentShareRecipient(IdMixin, Base):
    __tablename__ = "document_share_recipients"
    __table_args__ = (UniqueConstraint("share_id", "email", name="uq_share_recipients_email"),)

    share_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("document_shares.id", ondelete="CASCADE"), nullable=False, index=True
    )
    email: Mapped[str] = mapped_column(String(200), nullable=False)
    token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    view_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_viewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    share: Mapped[DocumentShare] = relationship(back_populates="recipients")
