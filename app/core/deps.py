"""Autenticação e autorização no backend, em cada endpoint (§12.3)."""

from dataclasses import dataclass

import jwt
from fastapi import Depends, Header
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.errors import AppError
from app.core.security import decode_access_token
from app.models import Company, Permission, User, UserCompanyRole, role_permissions

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/token")


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    try:
        payload = decode_access_token(token)
    except jwt.PyJWTError:
        raise AppError("auth.invalid_token", "Sessão inválida ou expirada.", 401)
    if payload.get("typ") == "refresh":
        raise AppError("auth.invalid_token", "Use o access token, não o refresh token.", 401)
    if payload.get("typ") != "access":  # p. ex. o token de quem ainda não passou o segundo passo
        raise AppError("auth.invalid_token", "Sessão inválida ou expirada.", 401)
    return _token_user(db, payload)


def _token_user(db: Session, payload: dict) -> User:
    user = db.get(User, payload.get("sub"))
    if user is None or user.status != "active" or user.tenant_id != payload.get("tid"):
        raise AppError("auth.invalid_token", "Sessão inválida ou expirada.", 401)
    return user


def pending_user(db: Session, token: str, *types: str) -> tuple[User, str]:
    """Utilizador de um token dos tipos indicados, e qual deles era."""
    try:
        payload = decode_access_token(token)
    except jwt.PyJWTError:
        payload = {}
    if payload.get("typ") not in types:
        raise AppError("auth.invalid_token", "O pedido expirou. Inicie sessão de novo.", 401)
    return _token_user(db, payload), payload["typ"]


def require_tenant_admin(user: User = Depends(get_current_user)) -> User:
    if not user.is_tenant_admin:
        raise AppError("auth.forbidden", "Operação reservada ao administrador da organização.", 403)
    return user


@dataclass(frozen=True)
class CompanyContext:
    user: User
    company: Company
    permissions: frozenset[str]

    def has(self, code: str) -> bool:
        return self.user.is_tenant_admin or code in self.permissions


def user_permissions(db: Session, user_id: str, company_id: str) -> frozenset[str]:
    rows = db.scalars(
        select(Permission.code)
        .join(role_permissions, role_permissions.c.permission_id == Permission.id)
        .join(UserCompanyRole, UserCompanyRole.role_id == role_permissions.c.role_id)
        .where(UserCompanyRole.user_id == user_id, UserCompanyRole.company_id == company_id)
        .distinct()
    ).all()
    return frozenset(rows)


def get_company_context(
    x_company_id: str = Header(..., alias="X-Company-Id", description="Empresa activa"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CompanyContext:
    company = db.get(Company, x_company_id)
    # Empresa de outro tenant responde como inexistente: não revela que existe.
    if company is None or company.tenant_id != user.tenant_id:
        raise AppError("company.not_found", "Empresa não encontrada.", 404)
    if company.status != "active":
        raise AppError("company.suspended", "A empresa está suspensa.", 403)
    if not user.is_tenant_admin:
        has_access = db.scalar(
            select(
                exists().where(UserCompanyRole.user_id == user.id, UserCompanyRole.company_id == company.id)
            )
        )
        if not has_access:
            raise AppError("company.no_access", "Sem acesso a esta empresa.", 403)
    return CompanyContext(user=user, company=company, permissions=user_permissions(db, user.id, company.id))


def require_permission(code: str):
    def _dependency(ctx: CompanyContext = Depends(get_company_context)) -> CompanyContext:
        if not ctx.has(code):
            raise AppError("auth.forbidden", f"Sem permissão para esta operação ({code}).", 403)
        return ctx

    return _dependency
