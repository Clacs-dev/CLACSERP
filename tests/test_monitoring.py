"""Estado do serviço, contadores, avisos técnicos e tarefas automáticas."""

from datetime import timedelta

import pytest

from app.core import metrics
from app.core.config import get_settings
from app.main import app
from app.models import BackupRun
from app.models.base import utcnow
from app.services import email as email_svc
from app.services import monitoring, scheduler
from tests.conftest import PASSWORD, login
from tests.test_accounts import api  # noqa: F401


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(monitoring, "_state", {"errors_seen": metrics.errors(), "last_email": 0.0})


@pytest.fixture()
def mailbox(monkeypatch):
    sent = []
    monkeypatch.setattr(email_svc, "send_email", lambda to, subject, body: sent.append(body) or True)
    monkeypatch.setattr(get_settings(), "monitor_email", "tecnico@empresa.co.ao")
    return sent


def _backup(session_factory, status, hours):
    with session_factory() as db:
        db.add(BackupRun(status=status, started_at=utcnow() - timedelta(hours=hours), error="disco cheio" if status == "failed" else None))
        db.commit()


def test_status_only_for_the_administrator(api, client, session_factory):  # noqa: F811
    _backup(session_factory, "ok", 5)
    out = api.ok("get", "/system/status")
    assert out["version"] == app.version and out["scheduler"]["last_run_at"] == scheduler.last_run_at()
    assert out["backup"]["last_ok_at"] and out["backup"]["last_failed_at"] is None and out["requests"]["total"] > 0
    assert out["database_up_to_date"] is False  # a base dos testes não nasce das migrações
    api.ok("post", "/users", {"email": "op@orga.example.com", "full_name": "Op", "password": PASSWORD}, 201)
    assert client.get("/api/v1/system/status", headers=login(client, "op@orga.example.com")).status_code == 403


def test_metrics_need_the_token(client, org_a, monkeypatch):
    assert client.get("/metrics").status_code == 404
    assert client.get("/metrics", headers={"Authorization": "Bearer "}).status_code == 404
    monkeypatch.setattr(get_settings(), "metrics_token", "segredo")
    assert client.get("/metrics", headers={"Authorization": "Bearer errado"}).status_code == 404
    client.get("/api/v1/users/um-id-qualquer", headers=login(client, org_a["admin_email"]))
    text = client.get("/metrics", headers={"Authorization": "Bearer segredo"}).text
    assert '/users/{user_id}",status="404"}' in text  # a rota, com ou sem o prefixo conforme a versão do FastAPI
    assert "um-id-qualquer" not in text and "clacs_events_pending 0" in text


def test_server_errors_are_counted_and_reported_once_an_hour(client, session_factory, mailbox, monkeypatch):
    assert monitoring.check(session_factory) is False  # tudo bem: silêncio

    def _boom(*_):
        raise RuntimeError("avaria")

    monkeypatch.setattr("app.api.v1.auth.verify_password", _boom)
    monkeypatch.setattr("app.api.v1.auth.select", _boom)
    before = metrics.errors()
    with pytest.raises(RuntimeError):
        client.post("/api/v1/auth/token", data={"username": "a", "password": "b"})
    assert metrics.errors() == before + 1
    assert monitoring.check(session_factory) is True and "1 pedido(s)" in mailbox[0]
    assert monitoring.check(session_factory) is False
    monitoring._state["last_email"] -= 3601
    assert monitoring.check(session_factory) is False  # os mesmos erros não se repetem


def test_backup_and_database_problems(session_factory, mailbox, monkeypatch):
    monkeypatch.setattr(get_settings(), "backup_dir", "x")
    _backup(session_factory, "ok", 40)
    assert "última cópia de segurança boa" in monitoring.problems(session_factory)[0]
    _backup(session_factory, "failed", 1)
    assert monitoring.problems(session_factory) == ["A última cópia de segurança falhou: disco cheio"]
    _backup(session_factory, "ok", 0)
    assert monitoring.problems(session_factory) == []

    def _down():
        raise ConnectionError

    assert monitoring.check(_down) is True and "não responde" in mailbox[0]


def test_nobody_configured_means_no_email(session_factory, mailbox, monkeypatch):
    monkeypatch.setattr(get_settings(), "monitor_email", "")
    monkeypatch.setattr(monitoring, "problems", lambda _: ["x"])
    assert monitoring.check(session_factory) is False and mailbox == []


def test_one_failing_job_does_not_stop_the_others(monkeypatch):
    done = []

    def _bad(*_):
        raise RuntimeError

    monkeypatch.setattr(scheduler, "JOBS", [_bad, lambda *_: done.append(1)])
    scheduler.run_jobs(None, None)
    assert done == [1] and scheduler.last_run_at() is not None


def test_scheduler_starts_and_stops(monkeypatch):
    from threading import Event

    ran = Event()
    monkeypatch.setattr(scheduler, "INTERVAL", 0.01)
    monkeypatch.setattr(scheduler, "JOBS", [lambda *_: ran.set()])
    stop = scheduler.start(None, None)
    assert ran.wait(5)
    stop.set()
