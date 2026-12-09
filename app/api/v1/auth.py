from fastapi import APIRouter, Depends, Request
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AppError
from app.core.security import create_access_token, verify_password
from app.models import Company, User, UserCompanyRole
from app.models.base import utcnow
from app.schemas.admin import MeCompany, MeOut, TokenOut
from app.services import audit

router = APIRouter(prefix="/auth", tags=["Autenticação"])


@router.post("/token", response_model=TokenOut, summary="Iniciar sessão (username = email)")
def login(request: Request, form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    email = form.username.strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    ip = request.client.host if request.client else None

    if user is None or not verify_password(form.password, user.password_hash):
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
    token, expires_in = create_access_token(user.id, user.tenant_id)
    return TokenOut(access_token=token, expires_in=expires_in)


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
