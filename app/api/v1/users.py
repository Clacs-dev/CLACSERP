from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import require_tenant_admin
from app.core.errors import AppError
from app.core.security import create_action_token, hash_password, unusable_password_hash
from app.models import Company, Role, User, UserCompanyRole
from app.schemas.admin import (
    AssignmentCreate,
    AssignmentOut,
    InviteOut,
    UserCreate,
    UserDetailOut,
    UserInvite,
    UserOut,
    UserUpdate,
)
from app.services import audit
from app.services import email as email_svc

router = APIRouter(prefix="/users", tags=["Administração — Utilizadores"])


def _get_user(db: Session, user_id: str, tenant_id: str) -> User:
    user = db.get(User, user_id)
    if user is None or user.tenant_id != tenant_id:
        raise AppError("user.not_found", "Utilizador não encontrado.", 404)
    return user


def _detail(db: Session, user: User) -> UserDetailOut:
    assignments = db.scalars(select(UserCompanyRole).where(UserCompanyRole.user_id == user.id)).all()
    return UserDetailOut(
        **UserOut.model_validate(user).model_dump(), assignments=[AssignmentOut.build(a) for a in assignments]
    )


@router.get("", response_model=list[UserOut], summary="Listar utilizadores")
def list_users(admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)):
    return db.scalars(select(User).where(User.tenant_id == admin.tenant_id).order_by(User.full_name)).all()


@router.post("", response_model=UserDetailOut, status_code=status.HTTP_201_CREATED,
             summary="Criar utilizador (com senha definida pelo administrador)")
def create_user(data: UserCreate, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)):
    email = data.email.lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise AppError("user.duplicate_email", "Já existe um utilizador com este email.", 409, "email")
    user = User(
        tenant_id=admin.tenant_id, email=email, full_name=data.full_name,
        password_hash=hash_password(data.password), is_tenant_admin=data.is_tenant_admin,
        created_by=admin.id, updated_by=admin.id,
    )
    db.add(user)
    db.flush()
    audit.record(
        db, action="create", entity="user", entity_id=user.id, tenant_id=admin.tenant_id, user_id=admin.id,
        changes={"email": email, "full_name": data.full_name, "is_tenant_admin": data.is_tenant_admin},
    )
    db.commit()
    return _detail(db, user)


@router.post("/invite", response_model=InviteOut, status_code=status.HTTP_201_CREATED,
             summary="Convidar utilizador (cria em estado 'invited' e envia o link por email)")
def invite_user(data: UserInvite, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)):
    email = data.email.lower()
    if db.scalar(select(User.id).where(User.email == email)):
        raise AppError("user.duplicate_email", "Já existe um utilizador com este email.", 409, "email")
    user = User(
        tenant_id=admin.tenant_id, email=email, full_name=data.full_name,
        password_hash=unusable_password_hash(), is_tenant_admin=data.is_tenant_admin,
        status="invited", created_by=admin.id, updated_by=admin.id,
    )
    db.add(user)
    db.flush()
    for a in data.assignments:
        company = db.get(Company, a.company_id)
        role = db.get(Role, a.role_id)
        if company is None or company.tenant_id != admin.tenant_id:
            raise AppError("company.not_found", "Empresa não encontrada.", 404, "company_id")
        if role is None or role.tenant_id != admin.tenant_id:
            raise AppError("role.not_found", "Perfil não encontrado.", 404, "role_id")
        db.add(UserCompanyRole(user_id=user.id, company_id=company.id, role_id=role.id,
                               created_by=admin.id, updated_by=admin.id))
    db.flush()

    settings = get_settings()
    token = create_action_token(user.id, "invite", settings.invite_token_expire_hours)
    link = f"{settings.app_base_url}/accept-invite?token={token}"
    sent = email_svc.send_email(
        email, "Convite para o CLACS ERP",
        f"Olá {user.full_name},\n\nFoi convidado(a) para o CLACS ERP. Defina a sua senha aqui:\n{link}\n\n"
        f"O link expira em {settings.invite_token_expire_hours // 24} dias.",
    )
    audit.record(
        db, action="invite", entity="user", entity_id=user.id, tenant_id=admin.tenant_id, user_id=admin.id,
        changes={"email": email, "assignments": len(data.assignments)},
    )
    db.commit()
    return InviteOut(
        user=_detail(db, user), email_sent=sent,
        invite_token=None if (sent or settings.is_production) else token,
    )


@router.get("/{user_id}", response_model=UserDetailOut, summary="Consultar utilizador")
def get_user(user_id: str, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)):
    return _detail(db, _get_user(db, user_id, admin.tenant_id))


@router.patch("/{user_id}", response_model=UserDetailOut,
              summary="Editar utilizador (nome, estado, administrador, redefinir senha)")
def update_user(
    user_id: str, data: UserUpdate, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)
):
    user = _get_user(db, user_id, admin.tenant_id)
    changes = data.model_dump(exclude_unset=True)
    if user.id == admin.id and (changes.get("status") == "blocked" or changes.get("is_tenant_admin") is False):
        raise AppError("user.self_lockout", "Não pode bloquear nem retirar a si próprio a administração.", 409)
    password = changes.pop("password", None)
    before = {k: getattr(user, k) for k in changes}
    for k, v in changes.items():
        setattr(user, k, v)
    logged = audit.diff(before, changes)
    if password:
        user.password_hash = hash_password(password)
        logged["password"] = {"old": None, "new": "redefinida"}
    user.updated_by = admin.id
    audit.record(
        db, action="update", entity="user", entity_id=user.id, tenant_id=admin.tenant_id,
        user_id=admin.id, changes=logged,
    )
    db.commit()
    return _detail(db, user)


@router.post("/{user_id}/assignments", response_model=AssignmentOut, status_code=status.HTTP_201_CREATED,
             summary="Atribuir perfil ao utilizador numa empresa")
def assign_role(
    user_id: str, data: AssignmentCreate, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)
):
    user = _get_user(db, user_id, admin.tenant_id)
    company = db.get(Company, data.company_id)
    role = db.get(Role, data.role_id)
    if company is None or company.tenant_id != admin.tenant_id:
        raise AppError("company.not_found", "Empresa não encontrada.", 404, "company_id")
    if role is None or role.tenant_id != admin.tenant_id:
        raise AppError("role.not_found", "Perfil não encontrado.", 404, "role_id")
    duplicate = db.scalar(
        select(UserCompanyRole.id).where(
            UserCompanyRole.user_id == user.id,
            UserCompanyRole.company_id == company.id,
            UserCompanyRole.role_id == role.id,
        )
    )
    if duplicate:
        raise AppError("assignment.duplicate", "O utilizador já tem este perfil nesta empresa.", 409)
    assignment = UserCompanyRole(
        user_id=user.id, company_id=company.id, role_id=role.id, created_by=admin.id, updated_by=admin.id
    )
    db.add(assignment)
    db.flush()
    audit.record(
        db, action="grant", entity="user", entity_id=user.id, tenant_id=admin.tenant_id,
        company_id=company.id, user_id=admin.id, changes={"role": role.code},
    )
    db.commit()
    db.refresh(assignment)
    return AssignmentOut.build(assignment)


@router.delete("/{user_id}/assignments/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Remover atribuição de perfil")
def revoke_role(
    user_id: str, assignment_id: str, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)
):
    user = _get_user(db, user_id, admin.tenant_id)
    assignment = db.get(UserCompanyRole, assignment_id)
    if assignment is None or assignment.user_id != user.id:
        raise AppError("assignment.not_found", "Atribuição não encontrada.", 404)
    audit.record(
        db, action="revoke", entity="user", entity_id=user.id, tenant_id=admin.tenant_id,
        company_id=assignment.company_id, user_id=admin.id, changes={"role": assignment.role.code},
    )
    db.delete(assignment)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
