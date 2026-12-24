import base64
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.config import get_settings
from app.core.errors import AppError

ALGORITHM = "HS256"


def unusable_password_hash() -> str:
    """Hash de uma senha aleatória impossível de adivinhar (p. ex. utilizador convidado)."""
    return hash_password(secrets.token_urlsafe(32))


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def _encode(user_id: str, tenant_id: str, token_type: str, expires_in: int, **claims) -> str:
    now = datetime.now(timezone.utc)
    payload = {"sub": user_id, "tid": tenant_id, "typ": token_type,
               "iat": now, "exp": now + timedelta(seconds=expires_in), **claims}
    return jwt.encode(payload, get_settings().secret_key, algorithm=ALGORITHM)


def create_access_token(user_id: str, tenant_id: str, mfa: bool = False) -> tuple[str, int]:
    expires_in = get_settings().access_token_expire_minutes * 60
    return _encode(user_id, tenant_id, "access", expires_in, mfa=mfa), expires_in


def create_refresh_token(user_id: str, tenant_id: str, mfa: bool = False) -> tuple[str, int]:
    """`mfa` diz se a sessão passou pelo segundo passo; sem isso não se renova quando ele é exigido."""
    expires_in = get_settings().refresh_token_expire_days * 24 * 3600
    return _encode(user_id, tenant_id, "refresh", expires_in, mfa=mfa), expires_in


PENDING_SECONDS = 600


def create_pending_token(user_id: str, tenant_id: str, token_type: str) -> str:
    """Prova de que a senha já foi aceite: '2fa' (falta o código) ou '2fa_setup' (falta activar o segundo passo)."""
    return _encode(user_id, tenant_id, token_type, PENDING_SECONDS)


def decode_access_token(token: str) -> dict:
    return jwt.decode(token, get_settings().secret_key, algorithms=[ALGORITHM])


def _cipher() -> Fernet:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"clacs-erp/two-factor").derive(
        get_settings().secret_key.encode("utf-8"))
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(value: str) -> str:
    return _cipher().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt(value: str) -> str | None:
    """None se a SECRET_KEY mudou desde que o valor foi cifrado."""
    try:
        return _cipher().decrypt(value.encode("ascii")).decode("utf-8")
    except InvalidToken:
        return None


def create_action_token(user_id: str, purpose: str, expires_hours: int) -> str:
    """Token assinado de uso único-ish para convite/reposição (purpose = 'invite' | 'reset')."""
    now = datetime.now(timezone.utc)
    payload = {"sub": user_id, "purpose": purpose, "iat": now,
               "exp": now + timedelta(hours=expires_hours)}
    return jwt.encode(payload, get_settings().secret_key, algorithm=ALGORITHM)


def decode_action_token(token: str, purpose: str) -> str:
    """Valida o token e devolve o user_id; levanta AppError se inválido/expirado/propósito errado."""
    try:
        payload = jwt.decode(token, get_settings().secret_key, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise AppError("auth.token_expired", "O link expirou. Peça um novo.", 400, "token")
    except jwt.PyJWTError:
        raise AppError("auth.token_invalid", "Link inválido.", 400, "token")
    if payload.get("purpose") != purpose:
        raise AppError("auth.token_invalid", "Link inválido.", 400, "token")
    return payload["sub"]
