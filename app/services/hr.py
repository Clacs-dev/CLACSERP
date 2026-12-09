"""Regras de negócio de Recursos Humanos (doc. mestre §10, Fase 7 — módulo de evolução).

Processamento salarial simples: cada colaborador tem salário base e componentes atribuídos (abonos/descontos,
valor fixo ou percentagem do base). O processamento mensal gera os recibos. As regras legais (INSS, IRT, etc.)
modelam-se como componentes e TÊM DE SER VALIDADAS com a legislação angolana.
"""

from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import Employee, EmployeeComponent, PayrollRun, Payslip, PayslipLine, SalaryComponent
from app.models.base import utcnow
from app.services import audit
from app.services.lookup import ensure_unique_code, get_in_company

CENT = Decimal("0.01")
ZERO = Decimal(0)


def money(value) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _log(db, ctx, action, entity, entity_id, changes=None, reason=None):
    audit.record(db, action=action, entity=entity, entity_id=entity_id, tenant_id=ctx.company.tenant_id,
                 company_id=ctx.company.id, user_id=ctx.user.id, changes=changes, reason=reason)


# ---------------------------------------------------------------------------
# Colaboradores
# ---------------------------------------------------------------------------
def create_employee(db: Session, ctx: CompanyContext, data) -> Employee:
    ensure_unique_code(db, Employee, ctx.company.id, data.code, "colaborador")
    emp = Employee(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id, **data.model_dump())
    db.add(emp)
    db.flush()
    _log(db, ctx, "create", "employee", emp.id, {"code": emp.code})
    return emp


def update_employee(db: Session, ctx: CompanyContext, emp: Employee, data) -> Employee:
    ensure_unique_code(db, Employee, ctx.company.id, data.code, "colaborador", exclude_id=emp.id)
    for f, v in data.model_dump().items():
        setattr(emp, f, v)
    emp.updated_by = ctx.user.id
    _log(db, ctx, "update", "employee", emp.id, {"code": emp.code})
    return emp


def set_employee_components(db: Session, ctx: CompanyContext, emp: Employee, items) -> Employee:
    emp.components.clear()
    for it in items:
        comp = get_in_company(db, SalaryComponent, it.component_id, ctx.company.id, "Componente", "component_id")
        emp.components.append(EmployeeComponent(component_id=comp.id, value_override=it.value_override))
    emp.updated_by = ctx.user.id
    _log(db, ctx, "update", "employee_components", emp.id, {"count": len(emp.components)})
    return emp


# ---------------------------------------------------------------------------
# Componentes salariais
# ---------------------------------------------------------------------------
def create_component(db: Session, ctx: CompanyContext, data) -> SalaryComponent:
    ensure_unique_code(db, SalaryComponent, ctx.company.id, data.code, "componente")
    comp = SalaryComponent(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id,
                           **data.model_dump())
    db.add(comp)
    db.flush()
    _log(db, ctx, "create", "salary_component", comp.id, {"code": comp.code})
    return comp


def update_component(db: Session, ctx: CompanyContext, comp: SalaryComponent, data) -> SalaryComponent:
    ensure_unique_code(db, SalaryComponent, ctx.company.id, data.code, "componente", exclude_id=comp.id)
    for f, v in data.model_dump().items():
        setattr(comp, f, v)
    comp.updated_by = ctx.user.id
    _log(db, ctx, "update", "salary_component", comp.id, {"code": comp.code})
    return comp


# ---------------------------------------------------------------------------
# Processamento salarial
# ---------------------------------------------------------------------------
def _component_amount(method: str, value: Decimal, base: Decimal) -> Decimal:
    return money(value) if method == "fixed" else money(base * value / Decimal(100))


def _build_payslip(db: Session, emp: Employee) -> Payslip:
    base = money(emp.base_salary)
    slip = Payslip(employee_id=emp.id, employee_code=emp.code, employee_name=emp.full_name, base_salary=base)
    slip.lines.append(PayslipLine(code="BASE", name="Salário base", kind="base", amount=base))
    gross, deductions = base, ZERO
    for ec in emp.components:
        comp = db.get(SalaryComponent, ec.component_id)
        if comp is None or comp.status != "active":
            continue
        value = ec.value_override if ec.value_override is not None else comp.value
        amount = _component_amount(comp.method, value, base)
        slip.lines.append(PayslipLine(code=comp.code, name=comp.name, kind=comp.kind, amount=amount))
        if comp.kind == "earning":
            gross += amount
        else:
            deductions += amount
    slip.gross, slip.deductions, slip.net = money(gross), money(deductions), money(gross - deductions)
    return slip


def create_run(db: Session, ctx: CompanyContext, data) -> PayrollRun:
    if not (1 <= data.month <= 12):
        raise AppError("hr.bad_month", "Mês inválido.", 422, "month")
    if db.scalar(select(PayrollRun.id).where(PayrollRun.company_id == ctx.company.id,
                                             PayrollRun.year == data.year, PayrollRun.month == data.month)):
        raise AppError("hr.run_exists", "Já existe um processamento para este mês.", 409)
    run = PayrollRun(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, year=data.year, month=data.month,
                     status="draft", run_date=data.run_date or today(), notes=data.notes, created_by=ctx.user.id)
    employees = db.scalars(select(Employee).where(Employee.company_id == ctx.company.id,
                                                  Employee.status == "active").order_by(Employee.code)).all()
    if not employees:
        raise AppError("hr.no_employees", "Não há colaboradores activos para processar.", 422)
    g = dd = n = ZERO
    for emp in employees:
        slip = _build_payslip(db, emp)
        run.payslips.append(slip)
        g += slip.gross
        dd += slip.deductions
        n += slip.net
    run.total_gross, run.total_deductions, run.total_net = money(g), money(dd), money(n)
    db.add(run)
    db.flush()
    _log(db, ctx, "create", "payroll_run", run.id, {"period": f"{data.year}-{data.month:02d}", "payslips": len(run.payslips)})
    return run


def approve_run(db: Session, ctx: CompanyContext, run: PayrollRun) -> PayrollRun:
    if run.status == "approved":
        return run
    if run.status != "draft":
        raise AppError("hr.run_state", "Só se aprova um processamento em rascunho.", 409)
    run.status, run.approved_at = "approved", utcnow()
    _log(db, ctx, "approve", "payroll_run", run.id, None)
    return run


def close_run(db: Session, ctx: CompanyContext, run: PayrollRun) -> PayrollRun:
    if run.status == "closed":
        return run
    if run.status != "approved":
        raise AppError("hr.run_state", "Só se fecha um processamento aprovado.", 409)
    run.status, run.closed_at = "closed", utcnow()
    _log(db, ctx, "close", "payroll_run", run.id, None)
    return run


def cancel_run(db: Session, ctx: CompanyContext, run: PayrollRun, reason: str | None) -> PayrollRun:
    if run.status == "cancelled":
        return run
    if run.status == "closed":
        raise AppError("hr.run_state", "Um processamento fechado não se anula.", 409)
    run.status = "cancelled"
    _log(db, ctx, "cancel", "payroll_run", run.id, None, reason)
    return run
