from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user, require_tenant_admin
from app.core.errors import AppError
from app.models import Permission, Role, User
from app.schemas.admin import PermissionOut, RoleCreate, RoleOut, RoleUpdate
from app.services import audit

router = APIRouter(tags=["Administração — Perfis e permissões"])


def _resolve_permissions(db: Session, codes: list[str]) -> list[Permission]:
    perms = db.scalars(select(Permission).where(Permission.code.in_(codes))).all()
    unknown = set(codes) - {p.code for p in perms}
    if unknown:
        raise AppError("role.unknown_permission", f"Permissões desconhecidas: {', '.join(sorted(unknown))}", 422, "permissions")
    return list(perms)


def _get_role(db: Session, role_id: str, tenant_id: str) -> Role:
    role = db.get(Role, role_id)
    if role is None or role.tenant_id != tenant_id:
        raise AppError("role.not_found", "Perfil não encontrado.", 404)
    return role


@router.get("/permissions", response_model=list[PermissionOut], summary="Listar permissões do sistema")
def list_permissions(_: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(Permission).order_by(Permission.code)).all()


@router.get("/roles", response_model=list[RoleOut], summary="Listar perfis")
def list_roles(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(Role).where(Role.tenant_id == user.tenant_id).order_by(Role.name)).all()


@router.post("/roles", response_model=RoleOut, status_code=status.HTTP_201_CREATED, summary="Criar perfil")
def create_role(data: RoleCreate, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)):
    if db.scalar(select(Role.id).where(Role.tenant_id == admin.tenant_id, Role.code == data.code)):
        raise AppError("role.duplicate_code", "Já existe um perfil com este código.", 409, "code")
    role = Role(
        tenant_id=admin.tenant_id, code=data.code, name=data.name, description=data.description,
        permissions=_resolve_permissions(db, data.permissions), created_by=admin.id, updated_by=admin.id,
    )
    db.add(role)
    db.flush()
    audit.record(
        db, action="create", entity="role", entity_id=role.id, tenant_id=admin.tenant_id,
        user_id=admin.id, changes=data.model_dump(),
    )
    db.commit()
    return role


@router.patch("/roles/{role_id}", response_model=RoleOut, summary="Editar perfil (nome, descrição, permissões)")
def update_role(
    role_id: str, data: RoleUpdate, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)
):
    role = _get_role(db, role_id, admin.tenant_id)
    if role.is_system:
        raise AppError("role.system", "Perfis de sistema não podem ser alterados.", 409)
    changes = data.model_dump(exclude_unset=True)
    before = {"name": role.name, "description": role.description, "permissions": sorted(p.code for p in role.permissions)}
    if "permissions" in changes:
        role.permissions = _resolve_permissions(db, changes["permissions"])
        changes["permissions"] = sorted(changes["permissions"])
    for k in ("name", "description"):
        if k in changes:
            setattr(role, k, changes[k])
    role.updated_by = admin.id
    audit.record(
        db, action="update", entity="role", entity_id=role.id, tenant_id=admin.tenant_id,
        user_id=admin.id, changes=audit.diff(before, changes),
    )
    db.commit()
    return role
