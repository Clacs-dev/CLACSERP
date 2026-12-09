from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import CompanyContext, get_current_user, require_permission, require_tenant_admin
from app.core.errors import AppError
from app.models import Company, User, UserCompanyRole
from app.schemas.admin import CompanyCreate, CompanyOut, CompanyUpdate
from app.services import audit
from app.services.bootstrap import ensure_company_defaults

router = APIRouter(prefix="/companies", tags=["Administração — Empresas"])


@router.get("", response_model=list[CompanyOut])
def list_companies(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    query = select(Company).where(Company.tenant_id == user.tenant_id)
    if not user.is_tenant_admin:
        query = query.where(
            Company.id.in_(select(UserCompanyRole.company_id).where(UserCompanyRole.user_id == user.id))
        )
    return db.scalars(query.order_by(Company.code)).all()


@router.post("", response_model=CompanyOut, status_code=status.HTTP_201_CREATED)
def create_company(data: CompanyCreate, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)):
    exists = db.scalar(select(Company.id).where(Company.tenant_id == admin.tenant_id, Company.code == data.code))
    if exists:
        raise AppError("company.duplicate_code", "Já existe uma empresa com este código.", 409, "code")
    company = Company(**data.model_dump(), tenant_id=admin.tenant_id, created_by=admin.id, updated_by=admin.id)
    db.add(company)
    db.flush()
    ensure_company_defaults(db, company)
    audit.record(
        db, action="create", entity="company", entity_id=company.id, tenant_id=admin.tenant_id,
        company_id=company.id, user_id=admin.id, changes=data.model_dump(mode="json"),
    )
    db.commit()
    return company


@router.get("/current", response_model=CompanyOut, summary="Empresa activa (cabeçalho X-Company-Id)")
def current_company(ctx: CompanyContext = Depends(require_permission("admin.companies.read"))):
    return ctx.company


@router.patch("/current", response_model=CompanyOut)
def update_company(
    data: CompanyUpdate,
    ctx: CompanyContext = Depends(require_permission("admin.companies.write")),
    db: Session = Depends(get_db),
):
    company = ctx.company
    changes = data.model_dump(exclude_unset=True, mode="json")
    if "status" in changes and not ctx.user.is_tenant_admin:
        raise AppError("auth.forbidden", "Só o administrador da organização pode suspender empresas.", 403, "status")
    before = {k: getattr(company, k) for k in changes}
    for k, v in changes.items():
        setattr(company, k, v)
    company.updated_by = ctx.user.id
    audit.record(
        db, action="update", entity="company", entity_id=company.id, tenant_id=company.tenant_id,
        company_id=company.id, user_id=ctx.user.id, changes=audit.diff(before, changes),
    )
    db.commit()
    return company
