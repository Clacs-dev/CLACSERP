"""Contratos de trabalho (doc. mestre §10).

Havendo contrato, é ele que manda no salário base e no tipo de contrato: a ficha do colaborador só os mostra.
Um aumento a meio do contrato faz-se renovando-o a partir dessa data, e assim fica o histórico.
Não se verificam os limites legais de duração e renovação: A VALIDAR com a Lei Geral do Trabalho.
"""

from datetime import date, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import Employee, EmployeeContract
from app.services.hr import _log
from app.services.lookup import get_in_company

FAR = date.max


def lock_employee(db: Session, employee_id: str) -> None:
    """Dois pedidos sobre o mesmo colaborador são avaliados um após o outro, até ao fim da transacção."""
    db.execute(update(Employee).where(Employee.id == employee_id).values(updated_at=Employee.updated_at)
               .execution_options(synchronize_session=False))


def last_day(c: EmployeeContract) -> date:
    return c.ended_on or c.end_date or FAR


def status_of(c: EmployeeContract) -> str:
    if c.start_date > today():
        return "scheduled"
    if last_day(c) >= today():
        return "active"
    return "ended" if c.ended_on else "expired"


def contracts_of(db: Session, employee_id: str) -> list[EmployeeContract]:
    return list(db.scalars(select(EmployeeContract).where(EmployeeContract.employee_id == employee_id)
                           .order_by(EmployeeContract.start_date).execution_options(populate_existing=True)))


def in_force(db: Session, employee_id: str, first: date, last: date) -> EmployeeContract | None:
    """O contrato que vale num período: o mais recente dos que o apanham."""
    found = [c for c in contracts_of(db, employee_id) if c.start_date <= last and last_day(c) >= first]
    return found[-1] if found else None


def _sync_employee(db: Session, contract: EmployeeContract) -> None:
    """A ficha mostra as condições do contrato em vigor."""
    if status_of(contract) != "active":
        return
    emp = db.get(Employee, contract.employee_id)
    emp.contract_type, emp.base_salary = contract.contract_type, contract.base_salary
    emp.position, emp.department = contract.position or emp.position, contract.department or emp.department
    if emp.hire_date is None:
        emp.hire_date = contract.start_date


def sync_all(db: Session, company_id: str) -> None:
    """Passa para as fichas os contratos agendados que entretanto começaram."""
    for c in db.scalars(select(EmployeeContract).where(EmployeeContract.company_id == company_id)):
        _sync_employee(db, c)


def _validate(contract: EmployeeContract, others: list[EmployeeContract]) -> None:
    if contract.contract_type == "fixed_term" and contract.end_date is None:
        raise AppError("hr.contract_end_required", "Um contrato a prazo precisa de data de fim.", 422, "end_date")
    if contract.contract_type == "permanent" and contract.end_date is not None:
        raise AppError("hr.contract_permanent", "Um contrato sem termo não tem data de fim.", 422, "end_date")
    if contract.end_date and contract.end_date < contract.start_date:
        raise AppError("hr.contract_dates", "O contrato acaba antes de começar.", 422, "end_date")
    if contract.trial_end_date and not contract.start_date <= contract.trial_end_date <= last_day(contract):
        raise AppError("hr.contract_trial", "O período experimental tem de caber no contrato.", 422, "trial_end_date")
    if any(o.start_date <= last_day(contract) and last_day(o) >= contract.start_date for o in others):
        raise AppError("hr.contract_overlap", "O colaborador já tem um contrato nestas datas: renove-o ou termine-o.", 409, "start_date")


def create(db: Session, ctx: CompanyContext, data) -> EmployeeContract:
    emp = get_in_company(db, Employee, data.employee_id, ctx.company.id, "Colaborador", "employee_id")
    lock_employee(db, emp.id)
    contract = EmployeeContract(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id,
                                **data.model_dump())
    _validate(contract, contracts_of(db, emp.id))
    db.add(contract)
    db.flush()
    _sync_employee(db, contract)
    _log(db, ctx, "create", "employee_contract", contract.id,
         {"employee": emp.code, "type": contract.contract_type, "salary": str(contract.base_salary)})
    return contract


def renew(db: Session, ctx: CompanyContext, contract: EmployeeContract, data) -> EmployeeContract:
    """Renova no fim ou, com `start_date` antes do fim, muda as condições a partir desse dia."""
    lock_employee(db, contract.employee_id)
    if contract.ended_on is not None:
        raise AppError("hr.contract_state", "Este contrato já foi terminado.", 409)
    start = data.start_date or (contract.end_date + timedelta(days=1) if contract.end_date else None)
    if start is None:
        raise AppError("hr.contract_start", "Num contrato sem fim, indique a partir de quando mudam as condições.", 422, "start_date")
    if start <= contract.start_date:
        raise AppError("hr.contract_dates", "O novo contrato tem de começar depois do actual.", 422, "start_date")
    if contract.end_date is None or start <= contract.end_date:
        contract.ended_on, contract.end_reason = start - timedelta(days=1), "Alteração de condições"
    new = EmployeeContract(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id,
        employee_id=contract.employee_id, previous_id=contract.id, start_date=start, end_date=data.end_date, notes=data.notes,
        contract_type=data.contract_type or contract.contract_type, position=data.position or contract.position,
        department=data.department or contract.department,
        base_salary=contract.base_salary if data.base_salary is None else data.base_salary)
    db.flush()
    _validate(new, contracts_of(db, contract.employee_id))
    db.add(new)
    db.flush()
    _sync_employee(db, new)
    _log(db, ctx, "renew", "employee_contract", new.id, {"previous": contract.id, "salary": str(new.base_salary)})
    return new


def end(db: Session, ctx: CompanyContext, contract: EmployeeContract, data) -> EmployeeContract:
    if contract.ended_on is not None:
        raise AppError("hr.contract_state", "Este contrato já foi terminado.", 409)
    if data.ended_on < contract.start_date or (contract.end_date and data.ended_on > contract.end_date):
        raise AppError("hr.contract_dates", "O último dia tem de cair dentro do contrato.", 422, "ended_on")
    contract.ended_on, contract.end_reason, contract.updated_by = data.ended_on, data.reason, ctx.user.id
    _log(db, ctx, "end", "employee_contract", contract.id, {"ended_on": data.ended_on.isoformat()}, data.reason)
    return contract


def listing(db: Session, company_id: str, employee_id: str | None = None, status: str | None = None,
            expiring_in_days: int | None = None) -> list[dict]:
    """`expiring_in_days` mostra os que acabam até lá, e os já caducados, que ainda não têm continuação."""
    query = select(EmployeeContract, Employee).join(Employee, EmployeeContract.employee_id == Employee.id).where(
        EmployeeContract.company_id == company_id)
    if employee_id:
        query = query.where(EmployeeContract.employee_id == employee_id)
    rows = db.execute(query).all()
    starts: dict[str, date] = {}
    for c, _ in rows:
        starts[c.employee_id] = max(starts.get(c.employee_id, c.start_date), c.start_date)
    out = []
    for c, emp in rows:
        state, final = status_of(c), last_day(c)
        if status and state != status:
            continue
        if expiring_in_days is not None and (
                c.ended_on or final == FAR or (final - today()).days > expiring_in_days
                or starts[c.employee_id] > c.start_date or emp.status != "active"):
            continue
        out.append({
            **{f: getattr(c, f) for f in (
                "id", "employee_id", "contract_type", "start_date", "end_date", "trial_end_date", "position", "department",
                "base_salary", "notes", "previous_id", "ended_on", "end_reason")},
            "employee_code": emp.code, "employee_name": emp.full_name, "status": state,
            "days_to_end": None if final == FAR else (final - today()).days})
    # primeiro os que acabam antes; os sem fim ficam no fim da lista
    return sorted(out, key=lambda r: (r["ended_on"] or r["end_date"] or FAR, r["employee_code"], r["start_date"]))
