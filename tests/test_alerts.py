"""Alertas por email: conteúdo, horas marcadas, repetição e permissões."""

from datetime import datetime, timedelta, timezone

import pytest

from app.core.clock import today
from app.core.config import get_settings
from app.models import AlertRule, AlertRun, OpenItem, PaymentPromise
from app.services import alerts
from app.services import email as email_svc
from tests.conftest import PASSWORD, login
from tests.test_accounts import Api, _issue_ft, api, base  # noqa: F401

RULE = {"name": "Direcção", "types": ["overdue_receivables"], "recipients": ["Chefe@empresa.co.ao", "chefe@empresa.co.ao"]}


@pytest.fixture()
def mailbox(monkeypatch):
    """Servidor de email a fingir: guarda o que sai e recusa quem estiver em `refuse`."""
    box = {"sent": [], "refuse": set()}

    def _send(to, subject, body, attachments=None, reply_to=None):
        if to in box["refuse"]:
            return False
        box["sent"].append((to, subject, body))
        return True

    monkeypatch.setattr(email_svc, "send_email", _send)
    monkeypatch.setattr(get_settings(), "smtp_host", "smtp.teste")
    return box


@pytest.fixture()
def overdue(api, base, session_factory):  # noqa: F811
    _issue_ft(api, base)
    with session_factory() as db:
        db.query(OpenItem).one().due_date = today() - timedelta(days=5)
        db.commit()


def _rule(api, code=201, **extra):  # noqa: F811
    r = api.post("/alerts/rules", {**RULE, **extra})
    assert r.status_code == code, r.text
    return r.json()


def _utc(value):  # o SQLite devolve sem fuso, o PostgreSQL com o da sessão
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _make_due(session_factory, minutes=1):
    with session_factory() as db:
        db.query(AlertRule).update({"next_run_at": datetime.now(timezone.utc) - timedelta(minutes=minutes)})
        db.commit()


def _run(session_factory):
    with session_factory() as db:
        return [r.status for r in alerts.run_due(db)]


def test_rule_validation(api):  # noqa: F811
    assert _rule(api)["recipients"] == ["chefe@empresa.co.ao"]
    _rule(api, 409)  # nome repetido
    for bad in ({"types": []}, {"types": ["nada"]}, {"recipients": ["sem-arroba"]}, {"hour": 24}, {"weekday": 0}):
        _rule(api, 422, name="Outra", **bad)


def test_next_run_is_in_luanda_time():
    rule = AlertRule(frequency="daily", weekday=1, hour=7, active=True)
    at = lambda *a: datetime(*a, tzinfo=timezone.utc)  # noqa: E731
    assert alerts.next_run(rule, at(2026, 3, 4, 5, 59)) == at(2026, 3, 4, 6)  # 7h em Luanda = 6h UTC
    assert alerts.next_run(rule, at(2026, 3, 4, 6)) == at(2026, 3, 5, 6)
    rule.frequency, rule.weekday, rule.hour = "weekly", 1, 0
    assert alerts.next_run(rule, at(2026, 3, 4, 12)) == at(2026, 3, 8, 23)  # segunda, 9 de Março, 0h em Luanda
    rule.active = False
    assert alerts.next_run(rule) is None


def test_email_goes_out_once_at_the_scheduled_time(api, overdue, mailbox, session_factory):  # noqa: F811
    _rule(api)
    assert _run(session_factory) == []  # ainda não chegou a hora
    _make_due(session_factory, minutes=60 * 24 * 4)  # serviço parado 4 dias
    assert _run(session_factory) == ["sent"] and _run(session_factory) == []
    (to, subject, body), = mailbox["sent"]
    assert to == "chefe@empresa.co.ao" and "1 alerta" in subject
    assert "Cliente Um, Lda" in body and "11 400,00 AOA" in body and "há 5 dia(s)" in body
    run, = api.ok("get", "/alerts/runs")
    assert run["trigger"] == "auto" and run["counts"] == {"overdue_receivables": 1}


def test_nothing_to_say_sends_nothing(api, mailbox, session_factory):  # noqa: F811
    _rule(api, types=list(alerts.TYPES))
    _make_due(session_factory)
    assert _run(session_factory) == ["empty"] and mailbox["sent"] == []


def test_two_instances_send_only_once(api, overdue, mailbox, session_factory):  # noqa: F811
    _rule(api)
    _make_due(session_factory)
    with session_factory() as one, session_factory() as two:
        first, second = one.query(AlertRule).one(), two.query(AlertRule).one()
        assert alerts._run_one(one, first) is not None and alerts._run_one(two, second) is None
    assert len(mailbox["sent"]) == 1


def test_failure_is_retried_only_for_who_missed_it(api, overdue, mailbox, session_factory):  # noqa: F811
    _rule(api, recipients=["a@empresa.co.ao", "b@empresa.co.ao"])
    mailbox["refuse"] = {"b@empresa.co.ao"}
    _make_due(session_factory)
    assert _run(session_factory) == ["partial"]
    _make_due(session_factory)
    assert _run(session_factory) == ["failed"]
    mailbox["refuse"] = set()
    _make_due(session_factory)
    assert _run(session_factory) == ["sent"]
    assert [to for to, *_ in mailbox["sent"]] == ["a@empresa.co.ao", "b@empresa.co.ao"]
    with session_factory() as db:
        rule = db.query(AlertRule).one()
        assert rule.attempts == 0 and rule.pending_recipients is None


def test_gives_up_after_three_attempts_until_next_time(api, overdue, mailbox, session_factory):  # noqa: F811
    _rule(api)
    mailbox["refuse"] = {"chefe@empresa.co.ao"}
    for _ in range(3):
        _make_due(session_factory)
        assert _run(session_factory) == ["failed"]
    with session_factory() as db:
        rule = db.query(AlertRule).one()
        assert rule.attempts == 0 and _utc(rule.next_run_at) == alerts.next_run(rule)
        assert db.query(AlertRun).count() == 3


def test_one_broken_rule_does_not_stop_the_others(api, overdue, mailbox, session_factory, monkeypatch):  # noqa: F811
    _rule(api, name="Avariada", types=["low_stock"])
    _rule(api)

    def _boom(*_):
        raise RuntimeError

    monkeypatch.setitem(alerts.TYPES, "low_stock", alerts.AlertType("x", "inventory.read", _boom))
    _make_due(session_factory)
    assert _run(session_factory) == ["sent"]


def test_every_kind_of_alert(api, base, overdue, mailbox, session_factory):  # noqa: F811
    emp = api.ok("post", "/hr/employees", {"code": "E001", "full_name": "Ana Paula", "base_salary": "100000"}, 201)
    api.ok("post", "/hr/contracts", {"employee_id": emp["id"], "contract_type": "fixed_term", "start_date": "2024-01-01",
           "end_date": (today() + timedelta(days=10)).isoformat(), "base_salary": "100000"}, 201)
    r = api.c.put("/api/v1/inventory/stock-levels", headers=api.h, json={"levels": [
        {"warehouse_id": base["principal"], "item_id": base["goods"]["id"], "min_quantity": "5", "max_quantity": "20"}]})
    assert r.status_code == 200, r.text
    item = api.ok("get", "/accounts/open-items?kind=receivable")["items"][0]
    api.ok("post", "/accounts/promises", {"open_item_id": item["id"], "amount": "100", "promised_date": today().isoformat()}, 201)
    with session_factory() as db:
        p = db.query(PaymentPromise).one()
        p.made_on, p.promised_date = today() - timedelta(days=9), today() - timedelta(days=2)
        db.commit()
    rule = _rule(api, types=list(alerts.TYPES))
    out = api.ok("get", f"/alerts/rules/{rule['id']}/preview")
    assert {k for k, n in out["counts"].items() if n} == {"low_stock", "contracts_ending", "overdue_receivables", "broken_promises"}
    for text in ("Ana Paula — o contrato acaba daqui a 10 dia(s)", "SEM STOCK", "faltam 100,00 AOA"):
        assert text in out["body"]
    assert mailbox["sent"] == []
    assert api.ok("post", f"/alerts/rules/{rule['id']}/send")["status"] == "sent" and len(mailbox["sent"]) == 1


def test_without_smtp_says_so(api, overdue, session_factory, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "smtp_host", "")
    rule = _rule(api)
    assert api.ok("get", "/alerts/types")["email_configured"] is False
    assert api.post(f"/alerts/rules/{rule['id']}/send").status_code == 409
    _make_due(session_factory)
    assert _run(session_factory) == ["failed"]
    assert "SMTP" in api.ok("get", "/alerts/runs")[0]["error"]


def test_permissions_and_isolation(api, client, org_a, org_b):  # noqa: F811
    rule = _rule(api, types=["contracts_ending"])
    other = Api(client, {**login(client, org_b["admin_email"]), "X-Company-Id": org_b["company_id"]})
    assert other.get(f"/alerts/rules/{rule['id']}/preview").status_code == 404
    assert other.ok("get", "/alerts/rules") == [] == other.ok("get", "/alerts/runs")

    # Quem não vê os salários não os recebe por email, nem muda o destinatário de um alerta que os traz
    uid = api.ok("post", "/users", {"email": "op@orga.example.com", "full_name": "Op", "password": PASSWORD}, 201)["id"]
    role = api.ok("post", "/roles", {"code": "alertas", "name": "Alertas", "permissions": [
        "admin.alerts.read", "admin.alerts.write", "accounts.read"]}, 201)
    api.ok("post", f"/users/{uid}/assignments", {"company_id": org_a["company_id"], "role_id": role["id"]}, 201)
    op = Api(client, {**login(client, "op@orga.example.com"), "X-Company-Id": org_a["company_id"]})
    _rule(op, name="Minha")
    _rule(op, 403, name="RH", types=["contracts_ending"])
    url = f"/api/v1/alerts/rules/{rule['id']}"
    assert client.put(url, json={**RULE, "name": "Trocada"}, headers=op.h).status_code == 403
    assert client.get(f"{url}/preview", headers=op.h).status_code == 403
    assert client.delete(url, headers=api.h).status_code == 204
