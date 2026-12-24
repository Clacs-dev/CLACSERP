"""Estado do serviço e avisos técnicos por email (doc. mestre §12.4)."""

import logging
import time
from datetime import timedelta, timezone

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core import metrics
from app.core.config import get_settings
from app.core.database import current_revision, head_revision
from app.models import BackupRun, DomainEvent
from app.models.base import utcnow
from app.services import backup, scheduler
from app.services import email as email_svc

logger = logging.getLogger("clacs.monitoring")

BACKUP_MAX_AGE = timedelta(hours=36)
QUIET_SECONDS = 3600  # no máximo um aviso por hora
_state = {"errors_seen": 0, "last_email": 0.0}


def _aware(value):
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


def _backup_state(db: Session) -> dict:
    good, bad = backup.last(db, "ok"), backup.last(db, "failed")
    good_at, bad_at = (_aware(r.started_at) if r else None for r in (good, bad))
    return {"automatic": bool(get_settings().backup_dir), "last_ok_at": good_at, "last_ok_rows": good.rows if good else None,
            "last_ok_size": good.size if good else None, "last_failed_at": bad_at}


def status(db: Session, tenant_id: str, version: str) -> dict:
    settings = get_settings()
    revision = current_revision(db.connection())
    pending = select(func.count()).select_from(DomainEvent).where(
        DomainEvent.tenant_id == tenant_id, DomainEvent.processed_at.is_(None))
    return {
        "version": version, "started_at": metrics.started_at_iso(), "database": db.get_bind().dialect.name,
        "database_up_to_date": revision == head_revision(), "email_configured": settings.smtp_configured,
        "scheduler": {"enabled": settings.scheduler_enabled, "last_run_at": scheduler.last_run_at()},
        "backup": _backup_state(db),
        "requests": {"total": sum(metrics.snapshot()[0].values()), "server_errors": metrics.errors()},
        "events": {"pending": db.scalar(pending), "with_error": db.scalar(pending.where(DomainEvent.last_error.is_not(None)))},
    }


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def prometheus(db: Session) -> str:
    counts, times = metrics.snapshot()
    lines = ["# TYPE clacs_requests_total counter"]
    lines += [f'clacs_requests_total{{method="{_label(m)}",route="{_label(r)}",status="{s}"}} {n}' for (m, r, s), n in sorted(counts.items())]
    lines.append("# TYPE clacs_request_seconds_total counter")
    lines += [f'clacs_request_seconds_total{{method="{_label(m)}",route="{_label(r)}"}} {t:.4f}' for (m, r), t in sorted(times.items())]
    good = backup.last(db, "ok")
    pending = db.scalar(select(func.count()).select_from(DomainEvent).where(DomainEvent.processed_at.is_(None)))
    last_tick = scheduler.last_run_at()
    for name, value in (("clacs_uptime_seconds", int(time.time() - metrics.started_at)),
                        ("clacs_events_pending", pending),
                        ("clacs_scheduler_last_run_timestamp_seconds", int(last_tick.timestamp()) if last_tick else 0),
                        ("clacs_backup_last_ok_timestamp_seconds", int(_aware(good.started_at).timestamp()) if good else 0)):
        lines += [f"# TYPE {name} gauge", f"{name} {value}"]
    return "\n".join(lines) + "\n"


def problems(session_factory) -> list[str]:
    found = []
    new_errors = metrics.errors() - _state["errors_seen"]
    if new_errors > 0:
        found.append(f"{new_errors} pedido(s) terminaram com erro do servidor (5xx). Procure nos registos por correlation_id.")
    try:
        with session_factory() as db:
            db.execute(text("SELECT 1"))
            if get_settings().backup_dir:
                newest = db.scalar(select(BackupRun).where(BackupRun.status != "running").order_by(BackupRun.started_at.desc()).limit(1))
                good = backup.last(db, "ok")
                if newest is not None and newest.status == "failed":
                    found.append(f"A última cópia de segurança falhou: {newest.error}")
                elif good is not None and utcnow() - _aware(good.started_at) > BACKUP_MAX_AGE:
                    found.append(f"A última cópia de segurança boa é de {_aware(good.started_at):%d/%m/%Y %H:%M} UTC.")
    except Exception as exc:  # noqa: BLE001
        found.append(f"A base de dados não responde ({type(exc).__name__}).")
    return found


def check(session_factory) -> bool:
    """Avisa por email, no máximo uma vez por hora. Devolve se enviou."""
    to = get_settings().monitor_email
    if not to or (_state["last_email"] and time.time() - _state["last_email"] < QUIET_SECONDS):
        return False
    seen, found = metrics.errors(), problems(session_factory)
    if not found or not email_svc.send_email(to, "CLACS ERP: atenção ao servidor", "\n".join(f"- {p}" for p in found) + "\n"):
        return False
    _state.update(errors_seen=seen, last_email=time.time())
    return True
