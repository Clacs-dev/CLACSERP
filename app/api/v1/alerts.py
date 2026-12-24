from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.core.errors import AppError
from app.models import AlertRule, AlertRun
from app.schemas.platform import AlertOptions, AlertPreview, AlertRuleIn, AlertRuleOut, AlertRunOut
from app.services import alerts as svc
from app.services import audit
from app.services.lookup import get_in_company

router = APIRouter(prefix="/alerts", tags=["Alertas por email"])

READ = require_permission("admin.alerts.read")
WRITE = require_permission("admin.alerts.write")


def _rule(db: Session, ctx: CompanyContext, rule_id: str) -> AlertRule:
    return get_in_company(db, AlertRule, rule_id, ctx.company.id, "Alerta")


@router.get("/types", response_model=AlertOptions, summary="Tipos de alerta e se o envio de email está configurado")
def types(_: CompanyContext = Depends(READ)):
    return {"types": [{"code": c, "title": t.title, "permission": t.permission} for c, t in svc.TYPES.items()],
            "email_configured": get_settings().smtp_configured}


@router.get("/rules", response_model=list[AlertRuleOut], summary="Alertas configurados")
def list_rules(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return db.scalars(select(AlertRule).where(AlertRule.company_id == ctx.company.id).order_by(AlertRule.name)).all()


@router.post("/rules", response_model=AlertRuleOut, status_code=status.HTTP_201_CREATED, summary="Criar alerta")
def create_rule(data: AlertRuleIn, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    rule = svc.save(db, ctx, None, data.model_dump())
    db.commit()
    return rule


@router.put("/rules/{rule_id}", response_model=AlertRuleOut, summary="Alterar alerta")
def update_rule(rule_id: str, data: AlertRuleIn, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    rule = svc.save(db, ctx, _rule(db, ctx, rule_id), data.model_dump())
    db.commit()
    return rule


@router.delete("/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Apagar alerta e o registo dos seus envios")
def delete_rule(rule_id: str, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    rule = _rule(db, ctx, rule_id)
    audit.record(db, action="delete", entity="alert_rule", entity_id=rule.id, tenant_id=rule.tenant_id,
                 company_id=rule.company_id, user_id=ctx.user.id, changes={"name": rule.name})
    db.delete(rule)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/rules/{rule_id}/preview", response_model=AlertPreview, summary="Ver o email que sairia agora, sem o enviar")
def preview(rule_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    rule = _rule(db, ctx, rule_id)
    svc.ensure_can_see(ctx, rule.types)
    return svc.digest(db, ctx.company, rule.types, rule.days_ahead)


@router.post("/rules/{rule_id}/send", response_model=AlertRunOut, summary="Enviar agora aos destinatários")
def send_now(rule_id: str, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    rule = _rule(db, ctx, rule_id)
    svc.ensure_can_see(ctx, rule.types)
    if not get_settings().smtp_configured:
        raise AppError("alerts.email_not_configured", "O envio de email (SMTP) não está configurado no servidor.", 409)
    run = svc.send(db, rule, "manual", rule.recipients)
    db.commit()
    return run


@router.get("/runs", response_model=list[AlertRunOut], summary="Envios feitos, do mais recente para o mais antigo")
def runs(rule_id: str | None = None, limit: int = Query(50, ge=1, le=200),
         ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    query = select(AlertRun).where(AlertRun.company_id == ctx.company.id)
    if rule_id:
        query = query.where(AlertRun.rule_id == rule_id)
    return db.scalars(query.order_by(AlertRun.created_at.desc()).limit(limit)).all()
