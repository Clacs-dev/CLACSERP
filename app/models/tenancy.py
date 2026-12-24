from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, Integer, String, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, DecimalType, IdMixin, TenantMixin, TimestampMixin


class Tenant(IdMixin, TimestampMixin, Base):
    """Organização cliente do serviço SaaS."""

    __tablename__ = "tenants"

    code: Mapped[str] = mapped_column(String(30), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)
    # Obriga todos os utilizadores a entrar com o segundo passo (§12.3).
    require_two_factor: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)


class Company(IdMixin, TimestampMixin, TenantMixin, Base):
    """Empresa legal/operacional dentro de um tenant."""

    __tablename__ = "companies"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code"),
        CheckConstraint("status IN ('active','suspended')", name="status"),
        CheckConstraint("fiscal_year_start_month BETWEEN 1 AND 12", name="fiscal_month"),
    )

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    legal_name: Mapped[str] = mapped_column(String(200), nullable=False)
    nif: Mapped[str | None] = mapped_column(String(30))
    address: Mapped[str | None] = mapped_column(String(300))
    city: Mapped[str | None] = mapped_column(String(100))
    country: Mapped[str] = mapped_column(String(2), default="AO", nullable=False)
    email: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(50))
    base_currency: Mapped[str] = mapped_column(String(3), default="AOA", nullable=False)
    fiscal_year_start_month: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    # Desconto máximo por linha sem aprovação (§4.5). Acima disto o documento fica pendente de aprovação.
    max_discount_pct: Mapped[Decimal] = mapped_column(
        DecimalType(7, 4), default=Decimal(10), server_default="10", nullable=False
    )
    # Custeio das existências: average (custo médio ponderado) ou fifo. Muda-se em PUT /inventory/valuation.
    stock_valuation: Mapped[str] = mapped_column(String(10), default="average", server_default="average", nullable=False)
    # Pagamentos a fornecedor acima deste valor exigem aprovação de outra pessoa (§12.2). 0 = sem aprovação.
    payment_approval_limit: Mapped[Decimal] = mapped_column(
        DecimalType(18, 2), default=Decimal(0), server_default="0", nullable=False
    )
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)
