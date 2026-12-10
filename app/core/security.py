from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

from app.core.config import get_settings

ALGORITHM = "HS256"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def _encode(user_id: str, tenant_id: str, token_type: str, expires_in: int) -> str:
    now = datetime.now(timezone.utc)
    payload = {"sub": user_id, "tid": tenant_id, "typ": token_type,
               "iat": now, "exp": now + timedelta(seconds=expires_in)}
    return jwt.encode(payload, get_settings().secret_key, algorithm=ALGORITHM)


def create_access_token(user_id: str, tenant_id: str) -> tuple[str, int]:
    expires_in = get_settings().access_token_expire_minutes * 60
    return _encode(user_id, tenant_id, "access", expires_in), expires_in


def create_refresh_token(user_id: str, tenant_id: str) -> tuple[str, int]:
    expires_in = get_settings().refresh_token_expire_days * 24 * 3600
    return _encode(user_id, tenant_id, "refresh", expires_in), expires_in


def decode_access_token(token: str) -> dict:
    return jwt.decode(token, get_settings().secret_key, algorithms=[ALGORITHM])
