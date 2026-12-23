from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.core.errors import AppError
from app.models import Employee, PayrollRun, SalaryComponent
from app.schemas.common import Page
from app.schemas.hr import (
    ComponentIn,
    ComponentOut,
    EmployeeComponentsIn,
    EmployeeIn,
    EmployeeOut,
    ReasonIn,
    RunIn,
    RunOut,
    RunSummaryOut,
)
from app.services import fiscal_print
from app.services import hr as svc
from app.services.lookup import get_in_company

router = APIRouter(prefix="/hr", tags=["Recursos Humanos"])

READ = require_permission("hr.read")
EMP = require_permission("hr.employees.write")
CONFIG = require_permission("hr.config.write")
PAY = require_permission("hr.payroll.write")


def _commit(db, obj):
    db.commit()
    db.refresh(obj)
    return obj


# ---------------------------------------------------------------------------
# Colaboradores
# ---------------------------------------------------------------------------
def _emp(db, ctx, eid) -> Employee:
    return get_in_company(db, Employee, eid, ctx.company.id, "Colaborador")


@router.get("/employees", response_model=Page[EmployeeOut], summary="Listar colaboradores")
def list_employees(
    q: str | None = Query(None, description="Código ou nome"),
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(Employee).where(Employee.company_id == ctx.company.id)
    if status_:
        query = query.where(Employee.status == status_)
    if q:
        like = f"%{q}%"
        query = query.where(or_(Employee.code.ilike(like), Employee.full_name.ilike(like)))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(Employee.code).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.post("/employees", response_model=EmployeeOut, status_code=status.HTTP_201_CREATED,
             summary="Criar colaborador")
def create_employee(data: EmployeeIn, ctx: CompanyContext = Depends(EMP), db: Session = Depends(get_db)):
    return _commit(db, svc.create_employee(db, ctx, data))


@router.get("/employees/{eid}", response_model=EmployeeOut, summary="Consultar colaborador")
def get_employee(eid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _emp(db, ctx, eid)


@router.patch("/employees/{eid}", response_model=EmployeeOut, summary="Editar colaborador")
def update_employee(eid: str, data: EmployeeIn, ctx: CompanyContext = Depends(EMP), db: Session = Depends(get_db)):
    return _commit(db, svc.update_employee(db, ctx, _emp(db, ctx, eid), data))


@router.put("/employees/{eid}/components", response_model=EmployeeOut, summary="Definir os componentes do colaborador")
def set_components(eid: str, data: EmployeeComponentsIn, ctx: CompanyContext = Depends(EMP), db: Session = Depends(get_db)):
    return _commit(db, svc.set_employee_components(db, ctx, _emp(db, ctx, eid), data.components))


# ---------------------------------------------------------------------------
# Componentes salariais
# ---------------------------------------------------------------------------
@router.get("/components", response_model=list[ComponentOut], summary="Listar componentes salariais")
def list_components(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return db.scalars(select(SalaryComponent).where(SalaryComponent.company_id == ctx.company.id)
                      .order_by(SalaryComponent.code)).all()


@router.post("/components", response_model=ComponentOut, status_code=status.HTTP_201_CREATED,
             summary="Criar componente salarial")
def create_component(data: ComponentIn, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    return _commit(db, svc.create_component(db, ctx, data))


@router.patch("/components/{cid}", response_model=ComponentOut, summary="Editar componente salarial")
def update_component(cid: str, data: ComponentIn, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    comp = get_in_company(db, SalaryComponent, cid, ctx.company.id, "Componente")
    return _commit(db, svc.update_component(db, ctx, comp, data))


# ---------------------------------------------------------------------------
# Processamento salarial
# ---------------------------------------------------------------------------
def _run(db, ctx, rid) -> PayrollRun:
    return get_in_company(db, PayrollRun, rid, ctx.company.id, "Processamento")


@router.get("/payroll-runs", response_model=Page[RunSummaryOut], summary="Listar processamentos salariais")
def list_runs(
    status_: str | None = Query(None, alias="status"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(PayrollRun).where(PayrollRun.company_id == ctx.company.id)
    if status_:
        query = query.where(PayrollRun.status == status_)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(PayrollRun.year.desc(), PayrollRun.month.desc())
                      .offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


@router.post("/payroll-runs", response_model=RunOut, status_code=status.HTTP_201_CREATED,
             summary="Processar o mês (gera os recibos dos colaboradores activos)")
def create_run(data: RunIn, ctx: CompanyContext = Depends(PAY), db: Session = Depends(get_db)):
    return _commit(db, svc.create_run(db, ctx, data))


@router.get("/payroll-runs/{rid}", response_model=RunOut, summary="Consultar processamento salarial")
def get_run(rid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _run(db, ctx, rid)


@router.post("/payroll-runs/{rid}/recalculate", response_model=RunOut,
             summary="Refazer os recibos com os dados actuais (rascunho ou anulado)")
def recalculate_run(rid: str, ctx: CompanyContext = Depends(PAY), db: Session = Depends(get_db)):
    return _commit(db, svc.recalculate_run(db, ctx, _run(db, ctx, rid)))


@router.get("/payroll-runs/{rid}/payslips/{pid}/pdf", summary="Recibo de vencimento em PDF")
def payslip_pdf(rid: str, pid: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    run = _run(db, ctx, rid)
    slip = next((p for p in run.payslips if p.id == pid), None)
    if slip is None:
        raise AppError("hr_payslips.not_found", "Recibo não encontrado.", 404)
    pdf = fiscal_print.build_payslip_pdf(ctx.company, run, slip, db.get(Employee, slip.employee_id))
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="recibo-{run.year}-{run.month:02d}.pdf"'})


@router.post("/payroll-runs/{rid}/approve", response_model=RunOut, summary="Aprovar processamento salarial")
def approve_run(rid: str, ctx: CompanyContext = Depends(PAY), db: Session = Depends(get_db)):
    return _commit(db, svc.approve_run(db, ctx, _run(db, ctx, rid)))


@router.post("/payroll-runs/{rid}/close", response_model=RunOut, summary="Fechar processamento salarial")
def close_run(rid: str, ctx: CompanyContext = Depends(PAY), db: Session = Depends(get_db)):
    return _commit(db, svc.close_run(db, ctx, _run(db, ctx, rid)))


@router.post("/payroll-runs/{rid}/cancel", response_model=RunOut, summary="Anular processamento salarial")
def cancel_run(rid: str, data: ReasonIn, ctx: CompanyContext = Depends(PAY), db: Session = Depends(get_db)):
    return _commit(db, svc.cancel_run(db, ctx, _run(db, ctx, rid), data.reason))
