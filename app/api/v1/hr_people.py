"""Recursos Humanos: contratos, férias e ausências, assiduidade, avaliação e formação."""

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.core.errors import AppError
from app.models import (
    Appraisal,
    AttendanceRecord,
    Employee,
    EmployeeContract,
    Holiday,
    LeaveRequest,
    Training,
    TrainingParticipant,
)
from app.schemas import hr as sch
from app.schemas.common import Page
from app.services import hr_contracts, hr_development, hr_time
from app.services.lookup import get_in_company

router = APIRouter(prefix="/hr", tags=["Recursos Humanos"])

READ = require_permission("hr.read")
EMP = require_permission("hr.employees.write")
CONFIG = require_permission("hr.config.write")
LEAVE = require_permission("hr.leaves.write")
APPROVE = require_permission("hr.leaves.approve")
DEV = require_permission("hr.development.write")


def _commit(db, obj):
    db.commit()
    db.refresh(obj)
    return obj


def _page(db, query, order, page, size):
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(*order).offset((page - 1) * size).limit(size)).all()
    return Page(items=rows, total=total, page=page, size=size)


def _emp(db, ctx, eid) -> Employee:
    return get_in_company(db, Employee, eid, ctx.company.id, "Colaborador")


# ---------------------------------------------------------------------------
# Contratos
# ---------------------------------------------------------------------------
def _contract(db, ctx, cid) -> EmployeeContract:
    return get_in_company(db, EmployeeContract, cid, ctx.company.id, "Contrato")


def _contract_out(db, contract) -> dict:
    db.commit()
    return next(r for r in hr_contracts.listing(db, contract.company_id, contract.employee_id) if r["id"] == contract.id)


@router.get("/contracts", response_model=Page[sch.ContractOut], summary="Listar contratos (os que acabam primeiro à frente)")
def list_contracts(
    employee_id: str | None = None,
    status_: Literal["scheduled", "active", "expired", "ended"] | None = Query(None, alias="status"),
    expiring_in_days: int | None = Query(None, ge=0, le=3650, description="Só os que acabam até lá, ou já caducaram, sem renovação"),
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    rows = hr_contracts.listing(db, ctx.company.id, employee_id, status_, expiring_in_days)
    return Page(items=rows[(page - 1) * size:page * size], total=len(rows), page=page, size=size)


@router.post("/contracts", response_model=sch.ContractOut, status_code=status.HTTP_201_CREATED, summary="Registar contrato")
def create_contract(data: sch.ContractIn, ctx: CompanyContext = Depends(EMP), db: Session = Depends(get_db)):
    return _contract_out(db, hr_contracts.create(db, ctx, data))


@router.post("/contracts/{cid}/renew", response_model=sch.ContractOut, status_code=status.HTTP_201_CREATED,
             summary="Renovar o contrato ou alterar as condições (ex.: aumento)")
def renew_contract(cid: str, data: sch.ContractRenewIn, ctx: CompanyContext = Depends(EMP), db: Session = Depends(get_db)):
    return _contract_out(db, hr_contracts.renew(db, ctx, _contract(db, ctx, cid), data))


@router.post("/contracts/{cid}/end", response_model=sch.ContractOut, summary="Terminar o contrato antes do prazo")
def end_contract(cid: str, data: sch.ContractEndIn, ctx: CompanyContext = Depends(EMP), db: Session = Depends(get_db)):
    return _contract_out(db, hr_contracts.end(db, ctx, _contract(db, ctx, cid), data))


# ---------------------------------------------------------------------------
# Feriados
# ---------------------------------------------------------------------------
@router.get("/holidays", response_model=list[sch.HolidayOut], summary="Listar feriados")
def list_holidays(year: int | None = Query(None, ge=2000, le=2100), ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    query = select(Holiday).where(Holiday.company_id == ctx.company.id).order_by(Holiday.day)
    if year:
        query = query.where(Holiday.day.between(date(year, 1, 1), date(year, 12, 31)))
    return db.scalars(query).all()


@router.post("/holidays", response_model=sch.HolidayOut, status_code=status.HTTP_201_CREATED, summary="Registar feriado")
def create_holiday(data: sch.HolidayIn, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    if db.scalar(select(Holiday.id).where(Holiday.company_id == ctx.company.id, Holiday.day == data.day)):
        raise AppError("hr.holiday_exists", "Este dia já está registado como feriado.", 409, "day")
    holiday = Holiday(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id, **data.model_dump())
    db.add(holiday)
    return _commit(db, holiday)


@router.delete("/holidays/{hid}", status_code=status.HTTP_204_NO_CONTENT, summary="Apagar feriado")
def delete_holiday(hid: str, ctx: CompanyContext = Depends(CONFIG), db: Session = Depends(get_db)):
    db.delete(get_in_company(db, Holiday, hid, ctx.company.id, "Feriado"))
    db.commit()


# ---------------------------------------------------------------------------
# Férias e ausências
# ---------------------------------------------------------------------------
def _leave(db, ctx, lid) -> LeaveRequest:
    return get_in_company(db, LeaveRequest, lid, ctx.company.id, "Ausência")


@router.get("/leaves", response_model=Page[sch.LeaveOut], summary="Listar férias e ausências")
def list_leaves(
    employee_id: str | None = None, kind: sch.LeaveKind | None = None,
    status_: str | None = Query(None, alias="status"), date_from: date | None = None, date_to: date | None = None,
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(LeaveRequest).where(LeaveRequest.company_id == ctx.company.id)
    for column, value in ((LeaveRequest.employee_id, employee_id), (LeaveRequest.kind, kind), (LeaveRequest.status, status_)):
        if value:
            query = query.where(column == value)
    if date_from:
        query = query.where(LeaveRequest.end_date >= date_from)
    if date_to:
        query = query.where(LeaveRequest.start_date <= date_to)
    return _page(db, query, (LeaveRequest.start_date.desc(), LeaveRequest.id), page, size)


@router.post("/leaves", response_model=sch.LeaveOut, status_code=status.HTTP_201_CREATED, summary="Pedir férias ou registar ausência")
def create_leave(data: sch.LeaveIn, ctx: CompanyContext = Depends(LEAVE), db: Session = Depends(get_db)):
    return _commit(db, hr_time.create_leave(db, ctx, data))


@router.post("/leaves/{lid}/decision", response_model=sch.LeaveOut, summary="Aprovar ou recusar")
def decide_leave(lid: str, data: sch.LeaveDecisionIn, ctx: CompanyContext = Depends(APPROVE), db: Session = Depends(get_db)):
    return _commit(db, hr_time.decide_leave(db, ctx, _leave(db, ctx, lid), data))


@router.post("/leaves/{lid}/cancel", response_model=sch.LeaveOut, summary="Anular férias ou ausência")
def cancel_leave(lid: str, data: sch.ReasonIn, ctx: CompanyContext = Depends(APPROVE), db: Session = Depends(get_db)):
    return _commit(db, hr_time.cancel_leave(db, ctx, _leave(db, ctx, lid), data.reason))


@router.get("/employees/{eid}/vacation-balance", response_model=sch.VacationBalanceOut, summary="Saldo de férias")
def vacation_balance(eid: str, year: int | None = Query(None, ge=2000, le=2100),
                     ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return hr_time.vacation_balance(db, _emp(db, ctx, eid), year or today().year)


@router.put("/employees/{eid}/vacation-balance/{year}", response_model=sch.VacationBalanceOut,
            summary="Definir os dias de férias de um ano (admissão a meio, dias transitados)")
def set_vacation_entitlement(eid: str, year: int, data: sch.EntitlementIn,
                             ctx: CompanyContext = Depends(EMP), db: Session = Depends(get_db)):
    if not 2000 <= year <= 2100:
        raise AppError("hr.bad_year", "Ano inválido.", 422, "year")
    out = hr_time.set_entitlement(db, ctx, _emp(db, ctx, eid), year, data)
    db.commit()
    return out


# ---------------------------------------------------------------------------
# Assiduidade
# ---------------------------------------------------------------------------
@router.put("/attendance", response_model=list[sch.AttendanceOut], summary="Registar ou corrigir presenças")
def save_attendance(data: sch.AttendanceIn, ctx: CompanyContext = Depends(LEAVE), db: Session = Depends(get_db)):
    rows = hr_time.save_attendance(db, ctx, data.records)
    db.commit()
    return rows


@router.get("/attendance", response_model=Page[sch.AttendanceOut], summary="Listar presenças")
def list_attendance(
    employee_id: str | None = None, date_from: date | None = None, date_to: date | None = None,
    page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    query = select(AttendanceRecord).where(AttendanceRecord.company_id == ctx.company.id)
    if employee_id:
        query = query.where(AttendanceRecord.employee_id == employee_id)
    if date_from:
        query = query.where(AttendanceRecord.day >= date_from)
    if date_to:
        query = query.where(AttendanceRecord.day <= date_to)
    return _page(db, query, (AttendanceRecord.day.desc(), AttendanceRecord.employee_id), page, size)


@router.get("/attendance/summary", response_model=list[sch.AttendanceSummaryOut],
            summary="Resumo do mês: presenças, ausências, faltas por explicar e horas extra")
def attendance_summary(year: int = Query(ge=2000, le=2100), month: int = Query(ge=1, le=12), employee_id: str | None = None,
                       ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return hr_time.attendance_summary(db, ctx, year, month, employee_id)


@router.delete("/attendance/{aid}", status_code=status.HTTP_204_NO_CONTENT, summary="Apagar uma presença")
def delete_attendance(aid: str, ctx: CompanyContext = Depends(LEAVE), db: Session = Depends(get_db)):
    hr_time.delete_attendance(db, ctx, get_in_company(db, AttendanceRecord, aid, ctx.company.id, "Presença"))
    db.commit()


# ---------------------------------------------------------------------------
# Avaliação de desempenho
# ---------------------------------------------------------------------------
def _appraisal(db, ctx, aid) -> Appraisal:
    return get_in_company(db, Appraisal, aid, ctx.company.id, "Avaliação")


@router.get("/appraisals", response_model=Page[sch.AppraisalOut], summary="Listar avaliações de desempenho")
def list_appraisals(employee_id: str | None = None, page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
                    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    query = select(Appraisal).where(Appraisal.company_id == ctx.company.id)
    if employee_id:
        query = query.where(Appraisal.employee_id == employee_id)
    return _page(db, query, (Appraisal.period_end.desc(), Appraisal.id), page, size)


@router.post("/appraisals", response_model=sch.AppraisalOut, status_code=status.HTTP_201_CREATED, summary="Criar avaliação (rascunho)")
def create_appraisal(data: sch.AppraisalIn, ctx: CompanyContext = Depends(DEV), db: Session = Depends(get_db)):
    return _commit(db, hr_development.save_appraisal(db, ctx, None, data))


@router.put("/appraisals/{aid}", response_model=sch.AppraisalOut, summary="Editar avaliação em rascunho")
def update_appraisal(aid: str, data: sch.AppraisalIn, ctx: CompanyContext = Depends(DEV), db: Session = Depends(get_db)):
    return _commit(db, hr_development.save_appraisal(db, ctx, _appraisal(db, ctx, aid), data))


@router.post("/appraisals/{aid}/close", response_model=sch.AppraisalOut, summary="Fechar avaliação (deixa de se alterar)")
def close_appraisal(aid: str, ctx: CompanyContext = Depends(DEV), db: Session = Depends(get_db)):
    return _commit(db, hr_development.close_appraisal(db, ctx, _appraisal(db, ctx, aid)))


# ---------------------------------------------------------------------------
# Formação
# ---------------------------------------------------------------------------
def _training(db, ctx, tid) -> Training:
    return get_in_company(db, Training, tid, ctx.company.id, "Formação")


@router.get("/trainings", response_model=Page[sch.TrainingOut], summary="Listar formações")
def list_trainings(employee_id: str | None = None, status_: str | None = Query(None, alias="status"),
                   page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
                   ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    query = select(Training).where(Training.company_id == ctx.company.id)
    if status_:
        query = query.where(Training.status == status_)
    if employee_id:
        query = query.where(Training.id.in_(
            select(TrainingParticipant.training_id).where(TrainingParticipant.employee_id == employee_id)))
    return _page(db, query, (Training.start_date.desc(), Training.id), page, size)


@router.post("/trainings", response_model=sch.TrainingOut, status_code=status.HTTP_201_CREATED, summary="Planear formação")
def create_training(data: sch.TrainingIn, ctx: CompanyContext = Depends(DEV), db: Session = Depends(get_db)):
    return _commit(db, hr_development.save_training(db, ctx, None, data))


@router.put("/trainings/{tid}", response_model=sch.TrainingOut, summary="Editar formação planeada")
def update_training(tid: str, data: sch.TrainingIn, ctx: CompanyContext = Depends(DEV), db: Session = Depends(get_db)):
    return _commit(db, hr_development.save_training(db, ctx, _training(db, ctx, tid), data))


@router.put("/trainings/{tid}/participants", response_model=sch.TrainingOut, summary="Definir participantes, notas e certificados")
def set_participants(tid: str, data: sch.ParticipantsIn, ctx: CompanyContext = Depends(DEV), db: Session = Depends(get_db)):
    return _commit(db, hr_development.set_participants(db, ctx, _training(db, ctx, tid), data.participants))


@router.post("/trainings/{tid}/complete", response_model=sch.TrainingOut, summary="Dar a formação por concluída")
def complete_training(tid: str, ctx: CompanyContext = Depends(DEV), db: Session = Depends(get_db)):
    return _commit(db, hr_development.finish_training(db, ctx, _training(db, ctx, tid), "completed"))


@router.post("/trainings/{tid}/cancel", response_model=sch.TrainingOut, summary="Anular formação")
def cancel_training(tid: str, data: sch.ReasonIn, ctx: CompanyContext = Depends(DEV), db: Session = Depends(get_db)):
    return _commit(db, hr_development.finish_training(db, ctx, _training(db, ctx, tid), "cancelled", data.reason))


@router.get("/certificates", response_model=list[sch.CertificateOut], summary="Certificados a caducar ou caducados")
def certificates(expiring_in_days: int = Query(60, ge=0, le=3650), ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return hr_development.certificates(db, ctx.company.id, expiring_in_days)
