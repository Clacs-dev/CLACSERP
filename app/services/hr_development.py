"""Avaliação de desempenho e formação (doc. mestre §10)."""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import Appraisal, AppraisalLine, Employee, Training, TrainingParticipant
from app.models.base import utcnow
from app.services.hr import _log
from app.services.lookup import get_in_company


def save_appraisal(db: Session, ctx: CompanyContext, appraisal: Appraisal | None, data) -> Appraisal:
    emp = get_in_company(db, Employee, data.employee_id, ctx.company.id, "Colaborador", "employee_id")
    creating = appraisal is None
    if creating:
        appraisal = Appraisal(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, status="draft", created_by=ctx.user.id)
        db.add(appraisal)
    elif appraisal.status != "draft":
        raise AppError("hr.appraisal_state", "Uma avaliação fechada já não se altera.", 409)
    for field, value in data.model_dump(exclude={"lines"}).items():
        setattr(appraisal, field, value)
    appraisal.updated_by = ctx.user.id
    appraisal.lines = [AppraisalLine(line_no=i, **ln.model_dump()) for i, ln in enumerate(data.lines, 1)]
    appraisal.score = (sum(ln.weight * ln.score for ln in data.lines) / sum(ln.weight for ln in data.lines)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)
    db.flush()
    _log(db, ctx, "create" if creating else "update", "appraisal", appraisal.id, {"employee": emp.code, "score": str(appraisal.score)})
    return appraisal


def close_appraisal(db: Session, ctx: CompanyContext, appraisal: Appraisal) -> Appraisal:
    if appraisal.status == "draft":
        appraisal.status, appraisal.closed_at = "closed", utcnow()
        _log(db, ctx, "close", "appraisal", appraisal.id, {"score": str(appraisal.score)})
    return appraisal


def save_training(db: Session, ctx: CompanyContext, training: Training | None, data) -> Training:
    creating = training is None
    if creating:
        training = Training(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, status="planned", created_by=ctx.user.id)
        db.add(training)
    elif training.status != "planned":
        raise AppError("hr.training_state", "Só se altera uma formação planeada.", 409)
    for field, value in data.model_dump().items():
        setattr(training, field, value)
    training.currency, training.updated_by = data.currency.upper(), ctx.user.id
    db.flush()
    _log(db, ctx, "create" if creating else "update", "training", training.id, {"title": training.title})
    return training


def set_participants(db: Session, ctx: CompanyContext, training: Training, items) -> Training:
    """Substitui a lista de participantes. Depois de concluída a formação ainda se lançam notas e certificados."""
    if training.status == "cancelled":
        raise AppError("hr.training_state", "Esta formação foi anulada.", 409)
    if len({p.employee_id for p in items}) != len(items):
        raise AppError("hr.training_repeated", "O mesmo colaborador aparece duas vezes.", 422, "participants")
    current = {p.employee_id: p for p in training.participants}
    result = []
    for p in items:
        emp = get_in_company(db, Employee, p.employee_id, ctx.company.id, "Colaborador", "participants")
        row = current.get(emp.id) or TrainingParticipant(employee_id=emp.id)
        for field, value in p.model_dump(exclude={"employee_id"}).items():
            setattr(row, field, value)
        result.append(row)
    training.participants = result
    training.updated_by = ctx.user.id
    db.flush()
    _log(db, ctx, "update", "training_participants", training.id, {"count": len(result)})
    return training


def finish_training(db: Session, ctx: CompanyContext, training: Training, status: str, reason: str | None = None) -> Training:
    if training.status == status:
        return training
    if training.status != "planned":
        raise AppError("hr.training_state", "A formação já foi concluída ou anulada.", 409)
    if status == "completed" and training.end_date > today():
        raise AppError("hr.training_not_over", "A formação ainda não terminou.", 409)
    training.status = status
    _log(db, ctx, status, "training", training.id, None, reason)
    return training


def certificates(db: Session, company_id: str, expiring_in_days: int) -> list[dict]:
    """Certificados que caducam até lá, ou que já caducaram. Se houver um mais recente da mesma formação, só conta esse."""
    latest: dict[tuple, dict] = {}
    for p, t, emp in db.execute(
            select(TrainingParticipant, Training, Employee).join(Training, TrainingParticipant.training_id == Training.id)
            .join(Employee, TrainingParticipant.employee_id == Employee.id)
            .where(Training.company_id == company_id, TrainingParticipant.status == "completed",
                   TrainingParticipant.valid_until.is_not(None), Employee.status == "active")):
        key = (emp.id, t.title.strip().lower())
        if key not in latest or p.valid_until > latest[key]["valid_until"]:
            latest[key] = {"employee_id": emp.id, "employee_name": emp.full_name, "training_id": t.id, "title": t.title,
                           "certificate": p.certificate, "valid_until": p.valid_until,
                           "days_to_end": (p.valid_until - today()).days}
    limit = today() + timedelta(days=expiring_in_days)
    return sorted((r for r in latest.values() if r["valid_until"] <= limit), key=lambda r: (r["valid_until"], r["employee_name"]))
