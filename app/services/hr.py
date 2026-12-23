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
    emp = Employee(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id, **data.model_dump(exclude_none=True))
    db.add(emp)
    db.flush()
    _log(db, ctx, "create", "employee", emp.id, {"code": emp.code})
    return emp


def update_employee(db: Session, ctx: CompanyContext, emp: Employee, data) -> Employee:
    from app.services import hr_contracts  # aqui, porque os contratos também usam este módulo

    ensure_unique_code(db, Employee, ctx.company.id, data.code, "colaborador", exclude_id=emp.id)
    if (data.base_salary, data.contract_type) != (emp.base_salary, emp.contract_type) and hr_contracts.contracts_of(db, emp.id):
        raise AppError("hr.salary_by_contract", "O salário e o tipo vêm do contrato: altere-os renovando o contrato.", 409, "base_salary")
    for f, v in data.model_dump().items():
        if v is None and f in ("work_days", "daily_hours", "vacation_days"):
            continue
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


def _build_payslip(db: Session, emp: Employee, year: int, month: int) -> Payslip | None:
    """Recibo do mês; None se o último contrato do colaborador foi terminado antes do mês começar."""
    from app.services import hr_contracts, hr_time

    first, last = hr_time.month_range(year, month)
    contract = hr_contracts.in_force(db, emp.id, first, last)
    if contract is None:
        past = [c for c in hr_contracts.contracts_of(db, emp.id) if c.start_date <= last]
        contract = past[-1] if past else None  # caducado sem renovação: continua a pagar-se até alguém decidir
        if contract is not None and contract.ended_on:
            return None
    base = money(contract.base_salary if contract else emp.base_salary)
    slip = Payslip(employee_id=emp.id, employee_code=emp.code, employee_name=emp.full_name, base_salary=base)
    slip.lines.append(PayslipLine(code="BASE", name="Salário base", kind="base", amount=base))
    gross, deductions = base, ZERO
    unpaid, month_days = hr_time.unpaid_days(db, emp, year, month)
    if unpaid and base:
        # desconto proporcional aos dias de trabalho do mês; as percentagens incidem sobre o que sobra. A VALIDAR (LGT)
        away = money(base * unpaid / month_days)
        slip.lines.append(PayslipLine(code="FALTAS", name=f"Ausências sem vencimento ({unpaid} de {month_days} dias)",
                                      kind="deduction", amount=away))
        deductions += away
    paid_base = base - deductions
    for ec in emp.components:
        comp = db.get(SalaryComponent, ec.component_id)
        if comp is None or comp.status != "active":
            continue
        value = ec.value_override if ec.value_override is not None else comp.value
        amount = _component_amount(comp.method, value, paid_base)
        slip.lines.append(PayslipLine(code=comp.code, name=comp.name, kind=comp.kind, amount=amount))
        if comp.kind == "earning":
            gross += amount
        else:
            deductions += amount
    slip.gross, slip.deductions, slip.net = money(gross), money(deductions), money(gross - deductions)
    return slip


def _fill_run(db: Session, ctx: CompanyContext, run: PayrollRun) -> None:
    from app.services import hr_contracts

    hr_contracts.sync_all(db, ctx.company.id)
    db.flush()
    employees = db.scalars(select(Employee).where(Employee.company_id == ctx.company.id,
                                                  Employee.status == "active").order_by(Employee.code)).all()
    slips = [s for s in (_build_payslip(db, emp, run.year, run.month) for emp in employees) if s is not None]
    if not slips:
        raise AppError("hr.no_employees", "Não há colaboradores activos para processar.", 422)
    run.payslips = slips
    run.total_gross = money(sum((s.gross for s in slips), ZERO))
    run.total_deductions = money(sum((s.deductions for s in slips), ZERO))
    run.total_net = money(sum((s.net for s in slips), ZERO))


def recalculate_run(db: Session, ctx: CompanyContext, run: PayrollRun) -> PayrollRun:
    """Refaz os recibos com os dados actuais. Um processamento anulado volta a rascunho (só há um por mês)."""
    if run.status not in ("draft", "cancelled"):
        raise AppError("hr.run_state", "Só se recalcula um processamento em rascunho ou anulado.", 409)
    before = str(run.total_net)
    _fill_run(db, ctx, run)
    run.status = "draft"
    _log(db, ctx, "recalculate", "payroll_run", run.id, {"total_net": [before, str(run.total_net)]})
    return run


def create_run(db: Session, ctx: CompanyContext, data) -> PayrollRun:
    if not (1 <= data.month <= 12):
        raise AppError("hr.bad_month", "Mês inválido.", 422, "month")
    if db.scalar(select(PayrollRun.id).where(PayrollRun.company_id == ctx.company.id,
                                             PayrollRun.year == data.year, PayrollRun.month == data.month)):
        raise AppError("hr.run_exists", "Já existe um processamento para este mês.", 409)
    run = PayrollRun(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, year=data.year, month=data.month,
                     status="draft", run_date=data.run_date or today(), notes=data.notes, created_by=ctx.user.id)
    _fill_run(db, ctx, run)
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
