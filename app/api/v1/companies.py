from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import CompanyContext, get_current_user, require_permission, require_tenant_admin
from app.core.errors import AppError
from app.models import Company, User, UserCompanyRole
from app.schemas.admin import CompanyCreate, CompanyOut, CompanyUpdate
from app.services import audit
from app.services import fiscalyear as fy_svc
from app.services.bootstrap import ensure_company_defaults

router = APIRouter(prefix="/companies", tags=["Administração — Empresas"])


@router.get("", response_model=list[CompanyOut], summary="Listar empresas")
def list_companies(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    query = select(Company).where(Company.tenant_id == user.tenant_id)
    if not user.is_tenant_admin:
        query = query.where(
            Company.id.in_(select(UserCompanyRole.company_id).where(UserCompanyRole.user_id == user.id))
        )
    return db.scalars(query.order_by(Company.code)).all()


@router.post("", response_model=CompanyOut, status_code=status.HTTP_201_CREATED, summary="Criar empresa")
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


def _apply_company_update(db: Session, user: User, company: Company, data: CompanyUpdate) -> Company:
    changes = data.model_dump(exclude_unset=True, mode="json")
    if "status" in changes and not user.is_tenant_admin:
        raise AppError("auth.forbidden", "Só o administrador da organização pode activar/suspender empresas.",
                       403, "status")
    month_changed = ("fiscal_year_start_month" in changes
                     and changes["fiscal_year_start_month"] != company.fiscal_year_start_month)
    if month_changed and fy_svc.has_movements(db, company.id):
        raise AppError("company.has_movements",
                       "Não é possível alterar o mês de início do exercício depois de haver movimentos.",
                       409, "fiscal_year_start_month")
    before = {k: getattr(company, k) for k in changes}
    for k, v in changes.items():
        setattr(company, k, v)
    company.updated_by = user.id
    if month_changed:
        # Sem movimentos: realinha o exercício corrente (datas e 12 períodos) ao novo mês de início.
        fy_svc.reseed_current_exercise(db, company, user.id)
    audit.record(
        db, action="update", entity="company", entity_id=company.id, tenant_id=company.tenant_id,
        company_id=company.id, user_id=user.id, changes=audit.diff(before, changes),
    )
    db.commit()
    db.refresh(company)
    return company


@router.patch("/current", response_model=CompanyOut, summary="Editar/activar/suspender a empresa activa")
def update_company(
    data: CompanyUpdate,
    ctx: CompanyContext = Depends(require_permission("admin.companies.write")),
    db: Session = Depends(get_db),
):
    return _apply_company_update(db, ctx.user, ctx.company, data)


@router.patch("/{company_id}", response_model=CompanyOut,
              summary="Editar/activar/suspender uma empresa da organização (admin da organização)")
def update_company_by_id(
    company_id: str,
    data: CompanyUpdate,
    admin: User = Depends(require_tenant_admin),
    db: Session = Depends(get_db),
):
    company = db.get(Company, company_id)
    if company is None or company.tenant_id != admin.tenant_id:
        raise AppError("company.not_found", "Empresa não encontrada.", 404)
    return _apply_company_update(db, admin, company, data)
