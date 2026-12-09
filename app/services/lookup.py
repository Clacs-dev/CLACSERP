from typing import TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError

M = TypeVar("M")


def get_in_company(db: Session, model: type[M], obj_id: str | None, company_id: str, label: str, field: str | None = None) -> M:
    """Carrega um registo garantindo que pertence à empresa activa (isolamento, §2.2)."""
    obj = db.get(model, obj_id) if obj_id else None
    if obj is None or obj.company_id != company_id:
        raise AppError(f"{model.__tablename__}.not_found", f"{label} não encontrado(a).", 404 if field is None else 422, field)
    return obj


def ensure_unique_code(db: Session, model, company_id: str, code: str, label: str, exclude_id: str | None = None) -> None:
    query = select(model.id).where(model.company_id == company_id, model.code == code)
    if exclude_id:
        query = query.where(model.id != exclude_id)
    if db.scalar(query):
        raise AppError(f"{model.__tablename__}.duplicate_code", f"Já existe {label} com o código {code}.", 409, "code")


def snapshot(obj, fields) -> dict:
    return {f: getattr(obj, f) for f in fields}
