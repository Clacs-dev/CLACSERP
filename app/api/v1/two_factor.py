from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user, oauth2_scheme, pending_user, require_tenant_admin
from app.core.errors import AppError
from app.core.security import verify_password
from app.models import User
from app.models.base import utcnow
from app.schemas.admin import (
    MessageOut,
    RecoveryCodesOut,
    SecurityPolicyIn,
    SecurityPolicyOut,
    TokenOut,
    TwoFactorCode,
    TwoFactorConfirmed,
    TwoFactorDisable,
    TwoFactorSetupIn,
    TwoFactorSetupOut,
    TwoFactorStatus,
    TwoFactorVerify,
)
from app.services import audit
from app.services import two_factor as svc

router = APIRouter(tags=["Autenticação em dois passos"])


def _password(user: User, password: str | None) -> None:
    if not password or not verify_password(password, user.password_hash):
        raise AppError("auth.invalid_credentials", "Palavra-passe incorrecta.", 401, "password")


@router.post("/auth/2fa/verify", response_model=TokenOut, summary="Segundo passo do início de sessão")
def verify(data: TwoFactorVerify, request: Request, db: Session = Depends(get_db)):
    user, _ = pending_user(db, data.two_factor_token, "2fa")
    svc.check(db, user, data.code)
    user.last_login_at = utcnow()
    audit.record(db, action="login", entity="user", entity_id=user.id, tenant_id=user.tenant_id, user_id=user.id,
                 ip_address=request.client.host if request.client else None, changes={"two_factor": True})
    db.commit()
    return svc.tokens(user, mfa=True)


@router.get("/auth/2fa", response_model=TwoFactorStatus, summary="Situação da minha conta")
def status(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return svc.status(db, user)


@router.post("/auth/2fa/setup", response_model=TwoFactorSetupOut, summary="Pedir a chave para a aplicação do telemóvel")
def setup(data: TwoFactorSetupIn, token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    user, kind = pending_user(db, token, "access", "2fa_setup")
    if kind == "access":  # o token de activação já prova que a senha acabou de ser escrita
        _password(user, data.password)
    out = svc.setup(db, user)
    db.commit()
    return out


@router.post("/auth/2fa/confirm", response_model=TwoFactorConfirmed,
             summary="Activar com o primeiro código (devolve os códigos de recuperação e uma sessão nova)")
def confirm(data: TwoFactorCode, token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    user, _ = pending_user(db, token, "access", "2fa_setup")
    codes = svc.confirm(db, user, data.code)
    user.last_login_at = utcnow()
    db.commit()
    return {**svc.tokens(user, mfa=True), "recovery_codes": codes}


@router.post("/auth/2fa/recovery-codes", response_model=RecoveryCodesOut,
             summary="Gerar novos códigos de recuperação (os anteriores deixam de servir)")
def recovery_codes(data: TwoFactorCode, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not svc.enabled(db, user):
        raise AppError("auth.two_factor_off", "A autenticação em dois passos não está activa.", 409)
    svc.check(db, user, data.code)
    codes = svc.new_recovery_codes(db, user)
    audit.record(db, action="recovery_codes_renewed", entity="user", entity_id=user.id, tenant_id=user.tenant_id, user_id=user.id)
    db.commit()
    return {"recovery_codes": codes}


@router.post("/auth/2fa/disable", response_model=MessageOut, summary="Desactivar na minha conta")
def disable(data: TwoFactorDisable, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _password(user, data.password)
    if svc.required(db, user):
        raise AppError("auth.two_factor_mandatory", "A organização obriga à autenticação em dois passos.", 409)
    svc.disable(db, user, data.code)
    db.commit()
    return MessageOut(message="Autenticação em dois passos desactivada.")


@router.post("/users/{user_id}/2fa/reset", response_model=MessageOut,
             summary="Retirar o segundo passo a quem perdeu o telemóvel e os códigos (administrador)")
def reset(user_id: str, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)):
    user = db.get(User, user_id)
    if user is None or user.tenant_id != admin.tenant_id:
        raise AppError("user.not_found", "Utilizador não encontrado.", 404)
    svc.reset(db, user, admin)
    db.commit()
    return MessageOut(message="Segundo passo retirado. O utilizador deve activá-lo de novo.")


@router.get("/organization/security", response_model=SecurityPolicyOut, summary="Regra da organização e quem ainda não activou")
def get_policy(admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)):
    return svc.policy(db, admin.tenant_id)


@router.put("/organization/security", response_model=SecurityPolicyOut, summary="Obrigar (ou não) todos ao segundo passo")
def put_policy(data: SecurityPolicyIn, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)):
    svc.set_policy(db, admin, data.require_two_factor)
    db.commit()
    return svc.policy(db, admin.tenant_id)
