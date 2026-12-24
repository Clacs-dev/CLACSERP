"""Tarefas automáticas, dentro do próprio serviço: alertas por email, cópia diária e avisos técnicos.

Cada tarefa reserva o seu trabalho na base antes de o fazer, por isso várias instâncias (ou um cron com
`scripts.run_jobs`) não o repetem. O erro de uma não impede as outras.
"""

import logging
from collections.abc import Callable
from datetime import datetime
from threading import Event, Thread

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.models.base import utcnow

logger = logging.getLogger("clacs.scheduler")

INTERVAL = 60
_last_run: datetime | None = None


def last_run_at() -> datetime | None:
    return _last_run


def _alerts(session_factory, _engine) -> None:
    from app.services import alerts
    with session_factory() as db:
        alerts.run_due(db)


def _backup(session_factory, engine) -> None:
    from app.services import backup
    backup.run_if_due(session_factory, engine)


def _monitor(session_factory, _engine) -> None:
    from app.services import monitoring
    monitoring.check(session_factory)


JOBS = [_alerts, _backup, _monitor]


def run_jobs(session_factory: Callable[[], Session], engine: Engine) -> None:
    global _last_run
    for job in JOBS:
        try:
            job(session_factory, engine)
        except Exception:  # noqa: BLE001
            logger.exception("Falha na tarefa automática %s.", job.__name__)
    _last_run = utcnow()


def start(session_factory: Callable[[], Session], engine: Engine) -> Event:
    """Arranca a linha de execução. Para a parar: `.set()` no que devolve."""
    stop = Event()

    def loop():
        while not stop.wait(INTERVAL):
            run_jobs(session_factory, engine)

    Thread(target=loop, name="clacs-tarefas", daemon=True).start()
    return stop
