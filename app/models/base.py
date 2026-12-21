import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import DateTime, ForeignKey, Integer, MetaData, Numeric, String
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column
from sqlalchemy.types import TypeDecorator

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def new_uuid() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class DecimalType(TypeDecorator):
    """Valores monetários/quantidades sem FLOAT (doc. mestre §13.1).

    PostgreSQL: NUMERIC(p, s). SQLite: texto, para não perder precisão (o SQLite
    guardaria NUMERIC como REAL). Somas devem ser feitas em Python enquanto em SQLite.
    """

    impl = String(40)
    cache_ok = True

    def __init__(self, precision: int = 18, scale: int = 4):
        super().__init__()
        self.precision = precision
        self.scale = scale

    def load_dialect_impl(self, dialect):
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(40))
        return dialect.type_descriptor(Numeric(self.precision, self.scale))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        quantized = Decimal(value).quantize(Decimal(1).scaleb(-self.scale))
        return str(quantized) if dialect.name == "sqlite" else quantized

    def process_result_value(self, value, dialect):
        return None if value is None else Decimal(value)


class IdMixin:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(36))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )
    updated_by: Mapped[str | None] = mapped_column(String(36))


class VersionMixin:
    """Concorrência optimista (§13.3): cada UPDATE confirma que a versão lida ainda é a actual.

    Se outro pedido alterou o registo entretanto, o SQLAlchemy levanta StaleDataError, nada é gravado e a
    API responde 409 `concurrency.conflict`. Usar em saldos e em documentos cujo estado tem efeitos.
    Um `update()` em massa não passa por esta verificação.
    """

    lock_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")

    @declared_attr.directive
    def __mapper_args__(cls) -> dict:
        return {"version_id_col": cls.__table__.c.lock_version}


class TenantMixin:
    @declared_attr
    def tenant_id(cls) -> Mapped[str]:
        return mapped_column(String(36), ForeignKey("tenants.id"), nullable=False, index=True)


class CompanyMixin(TenantMixin):
    @declared_attr
    def company_id(cls) -> Mapped[str]:
        return mapped_column(String(36), ForeignKey("companies.id"), nullable=False, index=True)
