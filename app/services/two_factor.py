"""Autenticação em dois passos (doc. mestre §12.3): senha + código da aplicação do telemóvel.

Códigos TOTP (RFC 6238: SHA-1, 6 algarismos, 30 segundos), aceites por qualquer aplicação do género
(Google Authenticator, Microsoft Authenticator, Authy…). Quem perder o telemóvel usa um código de recuperação.

Cada código serve uma só vez e, ao fim de 5 erros seguidos, é preciso esperar 15 minutos.
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import timedelta
from urllib.parse import quote

from reportlab.graphics import renderSVG
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.security import PENDING_SECONDS, create_access_token, create_pending_token, create_refresh_token, decrypt, encrypt
from app.models import Tenant, User, UserRecoveryCode, UserTwoFactor
from app.models.base import utcnow
from app.services import audit
from app.services import email as email_svc

ISSUER = "CLACS ERP"
STEP = 30
MAX_FAILURES = 5
LOCK = timedelta(minutes=15)
RECOVERY_CODES = 10


# ---------------------------------------------------------------------------
# Código do telemóvel
# ---------------------------------------------------------------------------
def current_step() -> int:
    return int(time.time()) // STEP


def code_at(secret: str, step: int) -> str:
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def _matching_step(secret: str, code: str) -> int | None:
    """Aceita o intervalo anterior e o seguinte, para relógios um pouco desacertados."""
    now = current_step()
    for step in (now, now - 1, now + 1):
        if hmac.compare_digest(code_at(secret, step), code):
            return step
    return None


# ---------------------------------------------------------------------------
# Estado
# ---------------------------------------------------------------------------
def _record(db: Session, user: User) -> UserTwoFactor | None:
    return db.scalar(select(UserTwoFactor).where(UserTwoFactor.user_id == user.id))


def enabled(db: Session, user: User) -> bool:
    record = _record(db, user)
    return record is not None and record.confirmed_at is not None


def required(db: Session, user: User) -> bool:
    return db.get(Tenant, user.tenant_id).require_two_factor


def status(db: Session, user: User) -> dict:
    record = _record(db, user)
    left = db.scalar(select(func.count()).select_from(UserRecoveryCode).where(
        UserRecoveryCode.user_id == user.id, UserRecoveryCode.used_at.is_(None)))
    active = record is not None and record.confirmed_at is not None
    return {"enabled": active, "enabled_at": record.confirmed_at if active else None,
            "required": required(db, user), "recovery_codes_left": left if active else 0}


def _log(db: Session, user: User, action: str, by: User | None = None, changes: dict | None = None) -> None:
    audit.record(db, action=action, entity="user", entity_id=user.id, tenant_id=user.tenant_id,
                 user_id=(by or user).id, changes=changes)


def _notify(db: Session, user: User, what: str) -> None:
    email_svc.send_after_commit(
        db, user.email, "Autenticação em dois passos — CLACS ERP",
        f"Olá {user.full_name},\n\n{what}\n\nSe não foi você, mude a senha e avise já o administrador.")


# ---------------------------------------------------------------------------
# Início de sessão
# ---------------------------------------------------------------------------
def tokens(user: User, mfa: bool) -> dict:
    access, access_exp = create_access_token(user.id, user.tenant_id, mfa)
    refresh, refresh_exp = create_refresh_token(user.id, user.tenant_id, mfa)
    return {"access_token": access, "expires_in": access_exp, "refresh_token": refresh, "refresh_expires_in": refresh_exp}


def pending(db: Session, user: User) -> dict | None:
    """O que falta a quem já acertou na senha. None = pode entrar."""
    if enabled(db, user):
        kind = "2fa"
    elif required(db, user):
        kind = "2fa_setup"
    else:
        return None
    return {"two_factor_required": kind == "2fa", "two_factor_setup_required": kind == "2fa_setup",
            "two_factor_token": create_pending_token(user.id, user.tenant_id, kind), "expires_in": PENDING_SECONDS}


def ensure_renewable(db: Session, user: User, mfa: bool) -> None:
    """Uma sessão aberta só com a senha deixa de se renovar assim que o segundo passo passa a ser exigido."""
    if not mfa and (enabled(db, user) or required(db, user)):
        raise AppError("auth.two_factor_required", "Inicie sessão de novo com o segundo passo.", 401)


# ---------------------------------------------------------------------------
# Verificação
# ---------------------------------------------------------------------------
def _count_attempt(db: Session, record: UserTwoFactor) -> None:
    """Conta a tentativa ANTES de ver o código e grava-a logo: pedidos simultâneos não passam o limite."""
    now = utcnow()
    mine = update(UserTwoFactor).where(UserTwoFactor.id == record.id).execution_options(synchronize_session=False)
    done = db.execute(mine.where(UserTwoFactor.failed_attempts < MAX_FAILURES)
                      .values(failed_attempts=UserTwoFactor.failed_attempts + 1, last_attempt_at=now)).rowcount
    done = done or db.execute(mine.where(or_(UserTwoFactor.last_attempt_at.is_(None), UserTwoFactor.last_attempt_at < now - LOCK))
                              .values(failed_attempts=1, last_attempt_at=now)).rowcount
    db.commit()
    if not done:
        raise AppError("auth.two_factor_locked", "Demasiados códigos errados. Aguarde 15 minutos.", 429, "code")


def _use_app_code(db: Session, record: UserTwoFactor, code: str) -> bool:
    secret = decrypt(record.secret)
    if secret is None:
        return False  # a SECRET_KEY mudou: só entra com um código de recuperação
    step = _matching_step(secret, code)
    # Condição no próprio UPDATE: o mesmo código em dois pedidos ao mesmo tempo só passa num.
    return step is not None and db.execute(
        update(UserTwoFactor).where(UserTwoFactor.id == record.id, UserTwoFactor.last_step < step)
        .values(last_step=step).execution_options(synchronize_session=False)).rowcount == 1


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode("ascii", "ignore")).hexdigest()


def _use_recovery_code(db: Session, user: User, code: str) -> bool:
    return db.execute(
        update(UserRecoveryCode).where(UserRecoveryCode.user_id == user.id, UserRecoveryCode.code_hash == _hash(code),
                                       UserRecoveryCode.used_at.is_(None))
        .values(used_at=utcnow()).execution_options(synchronize_session=False)).rowcount == 1


def check(db: Session, user: User, code: str, *, recovery: bool = True) -> None:
    """Gasta um código válido ou levanta erro. A tentativa falhada fica gravada."""
    record = _record(db, user)
    if record is None:
        raise AppError("auth.two_factor_off", "A autenticação em dois passos não está activa.", 409)
    _count_attempt(db, record)
    typed = "".join(ch for ch in code.upper() if ch.isalnum())
    by_app = typed.isdigit() and len(typed) == 6
    if by_app:
        ok = _use_app_code(db, record, typed)
    else:
        ok = recovery and _use_recovery_code(db, user, typed)
    if not ok:
        _log(db, user, "two_factor_failed")
        db.commit()
        raise AppError("auth.two_factor_code", "Código errado ou já usado.", 401, "code")
    db.execute(update(UserTwoFactor).where(UserTwoFactor.id == record.id).values(failed_attempts=0)
               .execution_options(synchronize_session=False))
    if not by_app:
        left = status(db, user)["recovery_codes_left"]
        _log(db, user, "recovery_code_used", changes={"left": left})
        _notify(db, user, f"Foi usado um código de recuperação para confirmar a sua identidade. Restam {left}.")


# ---------------------------------------------------------------------------
# Activar, desactivar, repor
# ---------------------------------------------------------------------------
def setup(db: Session, user: User) -> dict:
    """Gera a chave a ler na aplicação. Nada muda no início de sessão até se confirmar."""
    record = _record(db, user)
    if record is not None and record.confirmed_at is not None:
        raise AppError("auth.two_factor_on", "Já está activa. Para mudar de telemóvel, desactive-a primeiro.", 409)
    secret = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
    if record is None:
        record = UserTwoFactor(user_id=user.id, secret="")
        db.add(record)
    record.secret, record.last_step = encrypt(secret), 0
    uri = (f"otpauth://totp/{quote(ISSUER)}:{quote(user.email)}?secret={secret}&issuer={quote(ISSUER)}"
           f"&algorithm=SHA1&digits=6&period={STEP}")
    return {"secret": secret, "otpauth_uri": uri, "qr_svg": _qr_svg(uri)}


def _qr_svg(data: str) -> str:
    from app.services.sales_print import _qr
    return renderSVG.drawToString(_qr(data, 200))


def new_recovery_codes(db: Session, user: User) -> list[str]:
    db.execute(delete(UserRecoveryCode).where(UserRecoveryCode.user_id == user.id))
    codes = [base64.b32encode(secrets.token_bytes(10)).decode("ascii") for _ in range(RECOVERY_CODES)]
    db.add_all(UserRecoveryCode(user_id=user.id, code_hash=_hash(c)) for c in codes)
    return ["-".join(c[i:i + 4] for i in range(0, 16, 4)) for c in codes]


def confirm(db: Session, user: User, code: str) -> list[str]:
    record = _record(db, user)
    if record is None:
        raise AppError("auth.two_factor_setup", "Peça primeiro a chave em /auth/2fa/setup.", 409)
    if record.confirmed_at is not None:
        raise AppError("auth.two_factor_on", "A autenticação em dois passos já está activa.", 409)
    check(db, user, code, recovery=False)
    record.confirmed_at = utcnow()
    codes = new_recovery_codes(db, user)
    _log(db, user, "two_factor_enabled")
    _notify(db, user, "A autenticação em dois passos foi activada na sua conta.")
    return codes


def _remove(db: Session, user: User) -> None:
    db.execute(delete(UserRecoveryCode).where(UserRecoveryCode.user_id == user.id))
    db.execute(delete(UserTwoFactor).where(UserTwoFactor.user_id == user.id))


def disable(db: Session, user: User, code: str) -> None:
    if not enabled(db, user):
        raise AppError("auth.two_factor_off", "A autenticação em dois passos não está activa.", 409)
    check(db, user, code)
    _remove(db, user)
    _log(db, user, "two_factor_disabled")
    _notify(db, user, "A autenticação em dois passos foi desactivada na sua conta.")


def reset(db: Session, user: User, admin: User) -> None:
    """O administrador retira o segundo passo a quem perdeu o telemóvel e os códigos."""
    if user.id == admin.id:
        raise AppError("auth.two_factor_self", "Na sua própria conta, use um código de recuperação.", 409)
    if not enabled(db, user):
        raise AppError("auth.two_factor_off", "Este utilizador não tem a autenticação em dois passos activa.", 409)
    _remove(db, user)
    _log(db, user, "two_factor_reset", by=admin)
    _notify(db, user, "O administrador retirou a autenticação em dois passos da sua conta. Active-a de novo.")


# ---------------------------------------------------------------------------
# Regra da organização
# ---------------------------------------------------------------------------
def policy(db: Session, tenant_id: str) -> dict:
    protected = select(UserTwoFactor.user_id).where(UserTwoFactor.confirmed_at.is_not(None))
    missing = db.scalars(select(User).where(User.tenant_id == tenant_id, User.status == "active", User.id.not_in(protected))
                         .order_by(User.full_name)).all()
    return {"require_two_factor": db.get(Tenant, tenant_id).require_two_factor,
            "users_without_two_factor": [{"id": u.id, "full_name": u.full_name, "email": u.email} for u in missing]}


def set_policy(db: Session, admin: User, require: bool) -> None:
    tenant = db.get(Tenant, admin.tenant_id)
    if require and not enabled(db, admin):
        raise AppError("auth.two_factor_off", "Active primeiro a autenticação em dois passos na sua própria conta.", 409)
    if tenant.require_two_factor != require:
        audit.record(db, action="update", entity="tenant", entity_id=tenant.id, tenant_id=tenant.id, user_id=admin.id,
                     changes=audit.diff({"require_two_factor": tenant.require_two_factor}, {"require_two_factor": require}))
        tenant.require_two_factor = require
