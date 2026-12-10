from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.schemas.common import ORMModel

CodeStr = Annotated[str, Field(min_length=1, max_length=30, pattern=r"^[A-Za-z0-9_\-]+$")]


# ---------- Autenticação ----------
class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_token: str | None = None
    refresh_expires_in: int | None = None


class RefreshIn(BaseModel):
    refresh_token: str


class MeCompany(BaseModel):
    id: str
    code: str
    legal_name: str
    roles: list[str]


class MeOut(BaseModel):
    id: str
    email: str
    full_name: str
    tenant_id: str
    is_tenant_admin: bool
    companies: list[MeCompany]


# ---------- Empresas ----------
class CompanyBase(BaseModel):
    legal_name: str = Field(min_length=2, max_length=200)
    nif: str | None = Field(default=None, max_length=30)
    address: str | None = Field(default=None, max_length=300)
    city: str | None = Field(default=None, max_length=100)
    country: str = Field(default="AO", min_length=2, max_length=2)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=50)
    base_currency: str = Field(default="AOA", min_length=3, max_length=3)
    fiscal_year_start_month: int = Field(default=1, ge=1, le=12)
    max_discount_pct: Decimal = Field(default=Decimal(10), ge=0, le=100)
    payment_approval_limit: Decimal = Field(default=Decimal(0), ge=0, max_digits=18, decimal_places=2)


class CompanyCreate(CompanyBase):
    code: CodeStr


class CompanyUpdate(BaseModel):
    legal_name: str | None = Field(default=None, min_length=2, max_length=200)
    nif: str | None = Field(default=None, max_length=30)
    address: str | None = Field(default=None, max_length=300)
    city: str | None = Field(default=None, max_length=100)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=50)
    max_discount_pct: Decimal | None = Field(default=None, ge=0, le=100)
    payment_approval_limit: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=2)
    status: Literal["active", "suspended"] | None = None


class CompanyOut(ORMModel, CompanyBase):
    id: str
    code: str
    status: str
    created_at: datetime


# ---------- Perfis e permissões ----------
class PermissionOut(ORMModel):
    code: str
    module: str
    description: str


class RoleCreate(BaseModel):
    code: CodeStr
    name: str = Field(min_length=2, max_length=100)
    description: str | None = Field(default=None, max_length=300)
    permissions: list[str] = []


class RoleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=100)
    description: str | None = Field(default=None, max_length=300)
    permissions: list[str] | None = None


class RoleOut(ORMModel):
    id: str
    code: str
    name: str
    description: str | None
    is_system: bool
    permissions: list[str]

    @field_validator("permissions", mode="before")
    @classmethod
    def _codes(cls, v):
        return [p if isinstance(p, str) else p.code for p in v]


# ---------- Utilizadores ----------
class UserCreate(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=200)
    # bcrypt só considera 72 bytes
    password: str = Field(min_length=8, max_length=72)
    is_tenant_admin: bool = False


class UserUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=200)
    status: Literal["active", "blocked"] | None = None
    is_tenant_admin: bool | None = None
    password: str | None = Field(default=None, min_length=8, max_length=72)


class AssignmentOut(ORMModel):
    id: str
    company_id: str
    role_id: str
    role_code: str

    @classmethod
    def build(cls, a) -> "AssignmentOut":
        return cls(id=a.id, company_id=a.company_id, role_id=a.role_id, role_code=a.role.code)


class UserOut(ORMModel):
    id: str
    email: str
    full_name: str
    is_tenant_admin: bool
    status: str
    last_login_at: datetime | None
    created_at: datetime


class UserDetailOut(UserOut):
    assignments: list[AssignmentOut]


class AssignmentCreate(BaseModel):
    company_id: str
    role_id: str


# ---------- Séries ----------
class SeriesCreate(BaseModel):
    doc_type: str = Field(min_length=1, max_length=10)
    code: str = Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9]+$")
    fiscal_year: int = Field(ge=2000, le=2100)
    description: str | None = Field(default=None, max_length=200)
    next_number: int = Field(default=1, ge=1)
    is_default: bool = False


class SeriesOut(ORMModel):
    id: str
    doc_type: str
    code: str
    fiscal_year: int
    description: str | None
    next_number: int
    is_default: bool
    status: str
    created_at: datetime


# ---------- Auditoria ----------
class AuditLogOut(ORMModel):
    id: str
    company_id: str | None
    user_id: str | None
    action: str
    entity: str
    entity_id: str | None
    changes: dict | None
    reason: str | None
    ip_address: str | None
    correlation_id: str | None
    created_at: datetime
