"""Férias, ausências e assiduidade (doc. mestre §10).

Conta-se em dias de trabalho do colaborador: os dias da semana do seu horário, menos os feriados registados.
O que se paga ou não em cada tipo de ausência TEM DE SER VALIDADO com a Lei Geral do Trabalho.
"""

import calendar
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import AttendanceRecord, Employee, Holiday, LeaveRequest, PayrollRun, VacationEntitlement
from app.models.base import utcnow
from app.services.hr import _log
from app.services.hr_contracts import lock_employee
from app.services.lookup import get_in_company

UNPAID = ("unjustified", "unpaid")


def month_range(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _each_day(first: date, last: date):
    for i in range((last - first).days + 1):
        yield first + timedelta(days=i)


def holidays(db: Session, company_id: str, first: date, last: date) -> set[date]:
    return set(db.scalars(select(Holiday.day).where(Holiday.company_id == company_id, Holiday.day.between(first, last))))


def working_days(emp: Employee, first: date, last: date, off: set[date]) -> list[date]:
    return [d for d in _each_day(first, last) if str(d.isoweekday()) in emp.work_days and d not in off]


def _leaves(db: Session, employee_id: str, first: date, last: date, statuses=("approved",)) -> list[LeaveRequest]:
    return list(db.scalars(select(LeaveRequest).where(
        LeaveRequest.employee_id == employee_id, LeaveRequest.status.in_(statuses),
        LeaveRequest.start_date <= last, LeaveRequest.end_date >= first)))


def unpaid_days(db: Session, emp: Employee, year: int, month: int) -> tuple[int, int]:
    """(dias por pagar, dias de trabalho) do colaborador no mês."""
    first, last = month_range(year, month)
    days = working_days(emp, first, last, holidays(db, emp.company_id, first, last))
    away = [lv for lv in _leaves(db, emp.id, first, last) if not lv.paid]
    return sum(any(lv.start_date <= d <= lv.end_date for lv in away) for d in days), len(days)


# ---------------------------------------------------------------------------
# Férias e ausências
# ---------------------------------------------------------------------------
def vacation_balance(db: Session, emp: Employee, year: int) -> dict:
    special = db.scalar(select(VacationEntitlement.days).where(
        VacationEntitlement.employee_id == emp.id, VacationEntitlement.year == year))
    entitled = emp.vacation_days if special is None else special
    used = defaultdict(int)
    for lv in _leaves(db, emp.id, date(year, 1, 1), date(year, 12, 31), ("approved", "pending")):
        if lv.kind == "vacation":
            used[lv.status] += lv.days
    return {"employee_id": emp.id, "year": year, "entitled": entitled, "approved": used["approved"],
            "pending": used["pending"], "available": entitled - used["approved"] - used["pending"]}


def set_entitlement(db: Session, ctx: CompanyContext, emp: Employee, year: int, data) -> dict:
    row = db.scalar(select(VacationEntitlement).where(
        VacationEntitlement.employee_id == emp.id, VacationEntitlement.year == year))
    if row is None:
        row = VacationEntitlement(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, employee_id=emp.id,
                                  year=year, created_by=ctx.user.id)
        db.add(row)
    row.days, row.notes, row.updated_by = data.days, data.notes, ctx.user.id
    db.flush()
    _log(db, ctx, "update", "vacation_entitlement", emp.id, {"year": year, "days": data.days})
    return vacation_balance(db, emp, year)


def _check_payroll_open(db: Session, leave: LeaveRequest) -> None:
    """Uma ausência sem vencimento não pode mudar um mês cujos salários já foram aprovados."""
    if leave.paid:
        return
    period = PayrollRun.year * 12 + PayrollRun.month
    run = db.scalar(select(PayrollRun).where(
        PayrollRun.company_id == leave.company_id, PayrollRun.status.in_(("approved", "closed")),
        period >= leave.start_date.year * 12 + leave.start_date.month,
        period <= leave.end_date.year * 12 + leave.end_date.month).limit(1))
    if run is not None:
        raise AppError("hr.payroll_done", f"Os salários de {run.month:02d}/{run.year} já foram aprovados.", 409)


def create_leave(db: Session, ctx: CompanyContext, data) -> LeaveRequest:
    emp = get_in_company(db, Employee, data.employee_id, ctx.company.id, "Colaborador", "employee_id")
    if emp.status != "active":
        raise AppError("hr.employee_inactive", "O colaborador não está activo.", 422, "employee_id")
    if data.end_date < data.start_date or (data.end_date - data.start_date).days > 366:
        raise AppError("hr.leave_dates", "As datas da ausência não são válidas.", 422, "end_date")
    if data.kind == "vacation" and data.start_date.year != data.end_date.year:
        raise AppError("hr.vacation_year", "Férias que passam de um ano para o outro registam-se em dois pedidos.", 422, "end_date")
    lock_employee(db, emp.id)
    if _leaves(db, emp.id, data.start_date, data.end_date, ("pending", "approved")):
        raise AppError("hr.leave_overlap", "O colaborador já tem férias ou ausência nestas datas.", 409, "start_date")
    days = len(working_days(emp, data.start_date, data.end_date,
                            holidays(db, ctx.company.id, data.start_date, data.end_date)))
    if not days:
        raise AppError("hr.leave_no_days", "Não há dias de trabalho nestas datas.", 422, "start_date")
    if data.kind == "vacation":
        available = vacation_balance(db, emp, data.start_date.year)["available"]
        if days > available:
            raise AppError("hr.vacation_balance", f"Pede {days} dias e só tem {available} disponíveis.", 409, "end_date")
    leave = LeaveRequest(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, employee_id=emp.id, kind=data.kind,
        start_date=data.start_date, end_date=data.end_date, days=days,
        paid=data.kind not in UNPAID if data.paid is None else data.paid, notes=data.notes, created_by=ctx.user.id)
    db.add(leave)
    db.flush()
    _log(db, ctx, "create", "leave", leave.id, {"employee": emp.code, "kind": leave.kind, "days": days})
    return leave


def decide_leave(db: Session, ctx: CompanyContext, leave: LeaveRequest, data) -> LeaveRequest:
    if leave.status != "pending":
        raise AppError("hr.leave_state", "Este pedido já foi decidido.", 409)
    if data.decision == "approved":
        _check_payroll_open(db, leave)
        worked = db.scalar(select(AttendanceRecord.day).where(
            AttendanceRecord.employee_id == leave.employee_id,
            AttendanceRecord.day.between(leave.start_date, leave.end_date)).limit(1))
        if worked:
            raise AppError("hr.leave_worked", f"Há presença registada em {worked:%d/%m/%Y}: corrija-a primeiro.", 409)
    leave.status, leave.decision_reason = data.decision, data.reason
    leave.decided_by, leave.decided_at = ctx.user.id, utcnow()
    _log(db, ctx, data.decision, "leave", leave.id, {"days": leave.days}, data.reason)
    return leave


def cancel_leave(db: Session, ctx: CompanyContext, leave: LeaveRequest, reason: str | None) -> LeaveRequest:
    if leave.status == "cancelled":
        return leave
    if leave.status == "rejected":
        raise AppError("hr.leave_state", "Um pedido recusado não se anula.", 409)
    if leave.status == "approved":
        _check_payroll_open(db, leave)
    leave.status, leave.decision_reason, leave.updated_by = "cancelled", reason, ctx.user.id
    _log(db, ctx, "cancel", "leave", leave.id, None, reason)
    return leave


# ---------------------------------------------------------------------------
# Assiduidade
# ---------------------------------------------------------------------------
def save_attendance(db: Session, ctx: CompanyContext, records) -> list[AttendanceRecord]:
    """Regista ou corrige presenças: há uma por colaborador e dia. Ou entram todas ou nenhuma."""
    keys = [(r.employee_id, r.day) for r in records]
    if len(set(keys)) != len(keys):
        raise AppError("hr.attendance_repeated", "O mesmo colaborador aparece duas vezes no mesmo dia.", 422, "records")
    out = []
    for i, r in enumerate(records):
        field = f"records.{i}"
        emp = get_in_company(db, Employee, r.employee_id, ctx.company.id, "Colaborador", f"{field}.employee_id")
        if r.day > today():
            raise AppError("hr.attendance_future", "Não se regista presença em dias futuros.", 422, f"{field}.day")
        if _leaves(db, emp.id, r.day, r.day):
            raise AppError("hr.attendance_on_leave", f"{emp.code} está de férias ou ausência em {r.day:%d/%m/%Y}.", 409, f"{field}.day")
        start, stop = datetime.combine(r.day, r.check_in.replace(tzinfo=None)), datetime.combine(r.day, r.check_out.replace(tzinfo=None))
        if stop <= start:  # turno da noite
            stop += timedelta(days=1)
        worked = int((stop - start).total_seconds() // 60) - r.break_minutes
        if worked <= 0 or start == stop - timedelta(days=1):
            raise AppError("hr.attendance_times", "As horas de entrada, saída e pausa não dão tempo de trabalho.", 422, f"{field}.check_out")
        row = db.scalar(select(AttendanceRecord).where(AttendanceRecord.employee_id == emp.id, AttendanceRecord.day == r.day))
        if row is None:
            row = AttendanceRecord(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, employee_id=emp.id,
                                   day=r.day, created_by=ctx.user.id)
            db.add(row)
        else:
            _log(db, ctx, "update", "attendance", row.id, {
                "employee": emp.code, "day": r.day.isoformat(),
                "check_in": [str(row.check_in), str(start.time())], "check_out": [str(row.check_out), str(stop.time())]})
        row.check_in, row.check_out, row.break_minutes = start.time(), stop.time(), r.break_minutes
        row.worked_minutes, row.notes, row.updated_by = worked, r.notes, ctx.user.id
        out.append(row)
    db.flush()
    _log(db, ctx, "save", "attendance", ctx.company.id, {"records": len(out)})
    return out


def delete_attendance(db: Session, ctx: CompanyContext, row: AttendanceRecord) -> None:
    _log(db, ctx, "delete", "attendance", row.id, {"employee_id": row.employee_id, "day": row.day.isoformat(),
                                                    "worked_minutes": row.worked_minutes})
    db.delete(row)


def _hours(minutes) -> Decimal:
    return (Decimal(minutes) / 60).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def attendance_summary(db: Session, ctx: CompanyContext, year: int, month: int, employee_id: str | None = None) -> list[dict]:
    """Resumo do mês. As faltas por explicar só se apuram para quem tem presenças registadas nesse mês."""
    first, last = month_range(year, month)
    off = holidays(db, ctx.company.id, first, last)
    query = select(Employee).where(Employee.company_id == ctx.company.id).order_by(Employee.code)
    if employee_id:
        query = query.where(Employee.id == employee_id)
    present: dict[str, dict[date, int]] = defaultdict(dict)
    for r in db.scalars(select(AttendanceRecord).where(
            AttendanceRecord.company_id == ctx.company.id, AttendanceRecord.day.between(first, last))):
        present[r.employee_id][r.day] = r.worked_minutes
    away: dict[str, list[LeaveRequest]] = defaultdict(list)
    for lv in db.scalars(select(LeaveRequest).where(
            LeaveRequest.company_id == ctx.company.id, LeaveRequest.status == "approved",
            LeaveRequest.start_date <= last, LeaveRequest.end_date >= first)):
        away[lv.employee_id].append(lv)
    out = []
    for emp in db.scalars(query.where(or_(Employee.status == "active", Employee.id.in_(list(present) + list(away))))):
        days, worked = working_days(emp, max(first, emp.hire_date or first), last, off), present.get(emp.id, {})
        kinds: dict[str, int] = defaultdict(int)
        missing = []
        for d in days:
            leave = next((lv for lv in away.get(emp.id, []) if lv.start_date <= d <= lv.end_date), None)
            if leave:
                kinds[leave.kind] += 1
            elif worked and d not in worked and d < today():
                missing.append(d)
        normal = emp.daily_hours * 60
        extra = sum((max(m - normal, 0) if d in days else m for d, m in worked.items()), Decimal(0))
        out.append({"employee_id": emp.id, "employee_code": emp.code, "employee_name": emp.full_name, "work_days": len(days),
                    "days_present": len(worked), "leave_days": kinds, "unexplained_days": missing,
                    "worked_hours": _hours(sum(worked.values())), "overtime_hours": _hours(extra)})
    return out
