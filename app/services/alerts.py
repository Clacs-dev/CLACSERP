"""Alertas automáticos por email (doc. mestre §5.6, §8, §11).

Cada regra junta num só email os alertas escolhidos e envia-o, por dia ou por semana, aos seus destinatários.
Sem nada a avisar, não sai email. Um envio falhado repete-se até 3 vezes, só para quem ainda não o recebeu.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.clock import LUANDA, today
from app.core.config import get_settings
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import AlertRule, AlertRun, Company, OpenItem, Warehouse
from app.models.base import utcnow
from app.services import audit, hr_contracts, hr_development, lots, promises, replenishment
from app.services import email as email_svc

logger = logging.getLogger("clacs.alerts")

MAX_LINES = 20
MAX_ATTEMPTS = 3
RETRY = timedelta(minutes=30)
LEASE = timedelta(minutes=10)


def _day(value) -> str:
    return value.strftime("%d/%m/%Y")


def _num(value: Decimal) -> str:
    text = f"{value:,.4f}".rstrip("0").rstrip(".")
    return text.replace(",", " ").replace(".", ",")


def _money(value: Decimal, currency: str) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + f" {currency}"


def _when(days: int) -> str:
    if days == 0:
        return "hoje"
    return f"há {-days} dia(s)" if days < 0 else f"daqui a {days} dia(s)"


# ---------------------------------------------------------------------------
# O que se avisa
# ---------------------------------------------------------------------------
def _low_stock(db: Session, company_id: str, _days: int) -> list[str]:
    return [f"{r['item_code']} {r['description']} — armazém {r['warehouse_code']}: disponível {_num(r['available'])}, "
            f"mínimo {_num(r['min_quantity'])}" + (" (SEM STOCK)" if r["out_of_stock"] else "")
            for r in replenishment.status(db, company_id)]


def _lots(db: Session, company_id: str, _days: int) -> list[str]:
    names = dict(db.execute(select(Warehouse.id, Warehouse.code).where(Warehouse.company_id == company_id)).all())
    return [f"{r['item_code']} {r['description']} — lote {r['code']}, armazém {names.get(r['warehouse_id'], '?')}: "
            f"{_num(r['quantity'])} un., validade {_day(r['expiry_date'])} ({_when(r['days_left'])})"
            for r in lots.expiry_alerts(db, company_id)]


def _contracts(db: Session, company_id: str, days: int) -> list[str]:
    return [f"{r['employee_code']} {r['employee_name']} — o contrato acaba {_when(r['days_to_end'])}"
            for r in hr_contracts.listing(db, company_id, expiring_in_days=days)]


def _certificates(db: Session, company_id: str, days: int) -> list[str]:
    return [f"{r['employee_name']} — {r['title']}: válido até {_day(r['valid_until'])} ({_when(r['days_to_end'])})"
            for r in hr_development.certificates(db, company_id, days)]


def _overdue(kind: str) -> Callable[[Session, str, int], list[str]]:
    def lines(db: Session, company_id: str, _days: int) -> list[str]:
        rows = db.scalars(select(OpenItem).where(
            OpenItem.company_id == company_id, OpenItem.kind == kind, OpenItem.status != "settled",
            OpenItem.due_date < today()).order_by(OpenItem.due_date, OpenItem.source_doc_number)).all()
        return [f"{i.party_name or '?'} — {i.source_doc_number or i.source_doc_type}: "
                f"{_money(i.original_amount - i.settled_amount, i.currency)}, venceu {_day(i.due_date)} "
                f"({_when((i.due_date - today()).days)})"
                for i in rows if i.original_amount > i.settled_amount]
    return lines


def _promises(db: Session, company_id: str, _days: int) -> list[str]:
    return [f"{r['promise'].customer_name or '?'} — {r['item'].source_doc_number or '?'}: prometeu para "
            f"{_day(r['promise'].promised_date)}, faltam {_money(r['missing'], r['item'].currency)}"
            for r in promises.states(db, company_id) if r["status"] == "broken"]


@dataclass(frozen=True)
class AlertType:
    title: str
    permission: str  # quem configura o alerta tem de poder ver estes dados
    lines: Callable[[Session, str, int], list[str]]


TYPES: dict[str, AlertType] = {
    "low_stock": AlertType("Artigos no stock mínimo ou abaixo", "inventory.read", _low_stock),
    "expiring_lots": AlertType("Lotes expirados ou a expirar", "inventory.read", _lots),
    "contracts_ending": AlertType("Contratos de trabalho a acabar", "hr.read", _contracts),
    "certificates_expiring": AlertType("Certificados de formação a caducar", "hr.read", _certificates),
    "overdue_receivables": AlertType("Dívidas de clientes vencidas", "accounts.read", _overdue("receivable")),
    "overdue_payables": AlertType("Dívidas a fornecedores vencidas", "accounts.read", _overdue("payable")),
    "broken_promises": AlertType("Promessas de pagamento não cumpridas", "accounts.read", _promises),
}


def digest(db: Session, company: Company, types: list[str], days: int) -> dict:
    """O email, pronto a enviar. `counts` diz quantos casos há de cada tipo."""
    counts, parts = {}, []
    for code in types:
        lines = TYPES[code].lines(db, company.id, days)
        counts[code] = len(lines)
        if lines:
            more = [f"  … e mais {len(lines) - MAX_LINES}."] if len(lines) > MAX_LINES else []
            parts.append("\n".join([f"{TYPES[code].title.upper()} ({len(lines)})",
                                    *(f"  - {line}" for line in lines[:MAX_LINES]), *more]))
    total = sum(counts.values())
    body = (f"{company.legal_name} — situação em {_day(today())}\n\n" + "\n\n".join(parts)
            + f"\n\nVer no CLACS ERP: {get_settings().app_base_url}\n")
    name = " ".join(company.legal_name.split())
    return {"subject": f"{name}: {total} alerta(s) — {_day(today())}", "body": body if total else "", "counts": counts,
            "total": total}


# ---------------------------------------------------------------------------
# Regras
# ---------------------------------------------------------------------------
def next_run(rule: AlertRule, after: datetime | None = None) -> datetime | None:
    """Próxima hora marcada (hora de Luanda), sempre depois de `after`."""
    if not rule.active:
        return None
    after = (after or utcnow()).astimezone(LUANDA)
    slot = after.replace(hour=rule.hour, minute=0, second=0, microsecond=0)
    while slot <= after or (rule.frequency == "weekly" and slot.isoweekday() != rule.weekday):
        slot += timedelta(days=1)
    return slot.astimezone(timezone.utc)


def ensure_can_see(ctx: CompanyContext, types: list[str]) -> None:
    missing = sorted({TYPES[t].permission for t in types if not ctx.has(TYPES[t].permission)})
    if missing:
        raise AppError("auth.forbidden", f"Só pode enviar alertas de dados que pode consultar ({', '.join(missing)}).", 403, "types")


def save(db: Session, ctx: CompanyContext, rule: AlertRule | None, changes: dict) -> AlertRule:
    if rule is None:
        rule = AlertRule(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, created_by=ctx.user.id)
        db.add(rule)
        action, before = "create", {}
    else:
        ensure_can_see(ctx, rule.types)  # não mexe (nem troca destinatários) em alertas que não pode ver
        action, before = "update", {k: getattr(rule, k) for k in changes}
    ensure_can_see(ctx, changes.get("types", rule.types))
    name = changes.get("name")
    if name and db.scalar(select(AlertRule.id).where(
            AlertRule.company_id == ctx.company.id, AlertRule.name == name, AlertRule.id != rule.id)):
        raise AppError("alerts.duplicate_name", "Já existe um alerta com este nome.", 409, "name")
    for key, value in changes.items():
        setattr(rule, key, value)
    rule.updated_by, rule.attempts, rule.pending_recipients = ctx.user.id, 0, None
    rule.next_run_at = next_run(rule)
    db.flush()
    audit.record(db, action=action, entity="alert_rule", entity_id=rule.id, tenant_id=rule.tenant_id,
                 company_id=rule.company_id, user_id=ctx.user.id, changes=audit.diff(before, changes))
    return rule


# ---------------------------------------------------------------------------
# Envio
# ---------------------------------------------------------------------------
def send(db: Session, rule: AlertRule, trigger: str, recipients: list[str]) -> AlertRun:
    """Compõe, envia e regista. O email sai com a base livre: um servidor de correio lento não prende ninguém."""
    company = db.get(Company, rule.company_id)
    message = digest(db, company, rule.types, rule.days_ahead)
    db.commit()
    sent = []
    if message["total"]:
        sent = [to for to in recipients if email_svc.send_email(to, message["subject"], message["body"])]
    failed = [to for to in recipients if to not in sent] if message["total"] else []
    status = "empty" if not message["total"] else "sent" if not failed else "partial" if sent else "failed"
    error = None
    if failed:
        error = ("O envio de email (SMTP) não está configurado." if not get_settings().smtp_configured
                 else f"O servidor de email não aceitou {len(failed)} envio(s).")
    run = AlertRun(tenant_id=rule.tenant_id, company_id=rule.company_id, rule_id=rule.id, trigger=trigger,
                   status=status, counts=message["counts"], sent_to=sent, error=error)
    db.add(run)
    db.flush()
    return run


def _run_one(db: Session, rule: AlertRule) -> AlertRun | None:
    # Reserva: se houver duas instâncias do serviço, só uma apanha esta hora marcada.
    claimed = db.execute(update(AlertRule).where(AlertRule.id == rule.id, AlertRule.next_run_at == rule.next_run_at)
                         .values(next_run_at=utcnow() + LEASE).execution_options(synchronize_session=False)).rowcount
    db.commit()
    if not claimed:
        return None
    recipients = rule.pending_recipients or rule.recipients
    run = send(db, rule, "auto", recipients)
    left = [to for to in recipients if to not in run.sent_to] if run.status in ("failed", "partial") else []
    if left and rule.attempts + 1 < MAX_ATTEMPTS:
        rule.attempts, rule.pending_recipients, rule.next_run_at = rule.attempts + 1, left, utcnow() + RETRY
    else:
        rule.attempts, rule.pending_recipients, rule.next_run_at = 0, None, next_run(rule)
    db.commit()
    return run


def run_due(db: Session) -> list[AlertRun]:
    """Envia o que já passou da hora. Se o serviço esteve parado, envia uma vez ao voltar, não uma por cada dia perdido."""
    due = db.scalars(select(AlertRule).join(Company, Company.id == AlertRule.company_id).where(
        AlertRule.active.is_(True), AlertRule.next_run_at <= utcnow(), Company.status == "active")
        .order_by(AlertRule.next_run_at)).all()
    runs = []
    for rule in due:
        try:
            run = _run_one(db, rule)
        except Exception:  # noqa: BLE001 — o problema de uma empresa não pára os alertas das outras
            db.rollback()
            logger.exception("Falha no alerta %s.", rule.id)
            continue
        if run is not None:
            runs.append(run)
    return runs
