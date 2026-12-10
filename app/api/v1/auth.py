import jwt
from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AppError
from app.core.security import create_access_token, create_refresh_token, decode_access_token, verify_password
from app.models import Company, User, UserCompanyRole
from app.models.base import utcnow
from app.schemas.admin import MeCompany, MeOut, RefreshIn, TokenOut
from app.services import audit

router = APIRouter(prefix="/auth", tags=["Autenticação"])


def _tokens(user: User) -> TokenOut:
    access, access_exp = create_access_token(user.id, user.tenant_id)
    refresh, refresh_exp = create_refresh_token(user.id, user.tenant_id)
    return TokenOut(access_token=access, expires_in=access_exp,
                    refresh_token=refresh, refresh_expires_in=refresh_exp)


@router.post("/token", response_model=TokenOut, summary="Iniciar sessão (username = email)")
def login(
    request: Request,
    username: str = Form(..., description="Email do utilizador"),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    email = username.strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    ip = request.client.host if request.client else None

    if user is None or not verify_password(password, user.password_hash):
        audit.record(
            db,
            action="login_failed",
            entity="user",
            entity_id=user.id if user else None,
            tenant_id=user.tenant_id if user else None,
            changes={"email": email},
            ip_address=ip,
        )
        db.commit()
        raise AppError("auth.invalid_credentials", "Email ou palavra-passe incorrectos.", 401)
    if user.status != "active":
        raise AppError("auth.user_blocked", "Utilizador bloqueado. Contacte o administrador.", 403)

    user.last_login_at = utcnow()
    audit.record(db, action="login", entity="user", entity_id=user.id, tenant_id=user.tenant_id, user_id=user.id, ip_address=ip)
    db.commit()
    return _tokens(user)


@router.post("/refresh", response_model=TokenOut,
             summary="Renovar a sessão a partir do refresh token (devolve novos tokens)")
def refresh(data: RefreshIn, db: Session = Depends(get_db)):
    try:
        payload = decode_access_token(data.refresh_token)
    except jwt.PyJWTError:
        raise AppError("auth.invalid_token", "Refresh token inválido ou expirado.", 401)
    if payload.get("typ") != "refresh":
        raise AppError("auth.invalid_token", "O token fornecido não é um refresh token.", 401)
    user = db.get(User, payload.get("sub"))
    if user is None or user.status != "active" or user.tenant_id != payload.get("tid"):
        raise AppError("auth.invalid_token", "Sessão inválida ou expirada.", 401)
    return _tokens(user)  # rotação: devolve também um novo refresh token


@router.get("/me", response_model=MeOut, summary="Utilizador da sessão e empresas a que tem acesso")
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    roles_by_company: dict[str, list[str]] = {}
    for a in db.scalars(select(UserCompanyRole).where(UserCompanyRole.user_id == user.id)):
        roles_by_company.setdefault(a.company_id, []).append(a.role.code)

    query = select(Company).where(Company.tenant_id == user.tenant_id, Company.status == "active")
    if not user.is_tenant_admin:
        query = query.where(Company.id.in_(roles_by_company.keys()))
    companies = [
        MeCompany(id=c.id, code=c.code, legal_name=c.legal_name, roles=roles_by_company.get(c.id, []))
        for c in db.scalars(query.order_by(Company.code))
    ]
    return MeOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        tenant_id=user.tenant_id,
        is_tenant_admin=user.is_tenant_admin,
        companies=companies,
    )
