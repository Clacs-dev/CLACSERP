from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.core.catalog import DocumentTypeCode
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


class TwoFactorPending(BaseModel):
    """A senha está certa, mas ainda não há sessão."""

    two_factor_required: bool  # falta o código: POST /auth/2fa/verify
    two_factor_setup_required: bool  # a organização obriga: activar em /auth/2fa/setup com este token como Bearer
    two_factor_token: str
    expires_in: int


class TwoFactorVerify(BaseModel):
    two_factor_token: str
    code: str = Field(min_length=6, max_length=30, description="Código da aplicação ou de recuperação")


class TwoFactorSetupIn(BaseModel):
    password: str | None = Field(default=None, description="Obrigatória quando já há sessão aberta")


class TwoFactorSetupOut(BaseModel):
    secret: str
    otpauth_uri: str
    qr_svg: str


class TwoFactorCode(BaseModel):
    code: str = Field(min_length=6, max_length=30)


class TwoFactorDisable(TwoFactorCode):
    password: str


class RecoveryCodesOut(BaseModel):
    """Só aparecem aqui, uma vez: devem ser guardados fora do telemóvel."""

    recovery_codes: list[str]


class TwoFactorConfirmed(RecoveryCodesOut, TokenOut):
    pass


class TwoFactorStatus(BaseModel):
    enabled: bool
    enabled_at: datetime | None
    required: bool
    recovery_codes_left: int


class UserRef(BaseModel):
    id: str
    full_name: str
    email: str


class SecurityPolicyIn(BaseModel):
    require_two_factor: bool


class SecurityPolicyOut(SecurityPolicyIn):
    users_without_two_factor: list[UserRef]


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
    two_factor_enabled: bool = False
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
    country: str | None = Field(default=None, min_length=2, max_length=2)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=50)
    # Alterável só enquanto a empresa não tiver movimentos (realinha o exercício corrente).
    fiscal_year_start_month: int | None = Field(default=None, ge=1, le=12)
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


class UserInvite(BaseModel):
    """Convidar um utilizador: cria-o em estado `invited`, sem senha, e envia o link por email."""
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=200)
    is_tenant_admin: bool = False
    assignments: list[AssignmentCreate] = Field(default_factory=list)


class InviteOut(BaseModel):
    user: UserDetailOut
    email_sent: bool
    # Só quando o SMTP não está configurado (desenvolvimento): token para construir o link.
    invite_token: str | None = None


class AcceptInvite(BaseModel):
    token: str
    password: str = Field(min_length=8, max_length=72)


class ForgotPassword(BaseModel):
    email: EmailStr


class ResetPassword(BaseModel):
    token: str
    password: str = Field(min_length=8, max_length=72)


class MessageOut(BaseModel):
    message: str
    # Só quando o SMTP não está configurado (desenvolvimento): token para testes.
    reset_token: str | None = None


# ---------- Séries ----------
class SeriesCreate(BaseModel):
    doc_type: DocumentTypeCode = Field(description="Tipo de documento (obrigatório; ver GET /document-types)")
    code: str = Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9]+$",
                      description="Prefixo da série (ex.: A). Compõe o número: «FT A2026/15».")
    fiscal_year: int = Field(ge=2000, le=2100, description="Exercício (ano) a que a série pertence")
    description: str | None = Field(default=None, max_length=200, description="Descrição livre da série")
    next_number: int = Field(default=1, ge=1, description="Primeiro número a emitir (por defeito 1)")
    is_default: bool = Field(default=False, description="Série por defeito para este tipo e exercício")

    @field_validator("doc_type", mode="before")
    @classmethod
    def _upper_doc_type(cls, v):
        return v.upper() if isinstance(v, str) else v


class SeriesUpdate(BaseModel):
    description: str | None = Field(default=None, max_length=200)
    is_default: bool | None = None
    # Só pode avançar (reservar/saltar números), nunca recuar, para não reutilizar numeração.
    next_number: int | None = Field(default=None, ge=1)


class SeriesOut(ORMModel):
    id: str
    doc_type: str
    code: str
    fiscal_year: int
    fiscal_year_id: str | None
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
