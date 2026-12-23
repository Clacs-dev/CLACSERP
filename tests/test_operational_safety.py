"""Rejeição de pagamentos, emails depois de gravar e Idempotency-Key por utilizador."""

import pytest

from app.models import OpenItem
from app.services import accounts, email
from tests.conftest import PASSWORD, login
from tests.test_accounts import Api, api, base  # noqa: F401 — fixtures partilhadas


def _code(r, status, code):
    assert r.status_code == status and r.json()["error"]["code"] == code, r.text


def _second_admin(client, api, org):  # noqa: F811
    api.ok("post", "/users", {"email": "gestor@a.example.com", "full_name": "Gestor", "password": PASSWORD,
                              "is_tenant_admin": True}, 201)
    return Api(client, {**login(client, "gestor@a.example.com"), "X-Company-Id": org["company_id"]})


def test_reject_pending_payment(api, base, client, org_a, session_factory):  # noqa: F811
    api.ok("patch", "/companies/current", {"payment_approval_limit": "100"})
    inv = api.ok("post", "/purchasing/invoices", {
        "supplier_id": base["supplier"]["id"], "supplier_invoice_number": "F/1",
        "lines": [{"item_id": base["goods"]["id"], "quantity": "1", "unit_price": "1000"}]}, 201)
    api.ok("post", f"/purchasing/invoices/{inv['id']}/validate")
    item = api.ok("get", "/accounts/open-items?kind=payable")["items"][0]["id"]
    body = {"party_id": base["supplier"]["id"], "amount": "1140", "allocations": [{"open_item_id": item, "amount": "1140"}]}
    pending = api.ok("post", "/accounts/payments", body, 201)
    url = f"/accounts/payments/{pending['id']}"

    assert api.post(f"{url}/reject", {}).status_code == 422  # exige motivo
    done = api.ok("post", f"{url}/reject", {"reason": "Valor errado"})
    assert (done["status"], done["rejection_reason"], done["doc_number"], float(done["unapplied"])) == (
        "rejected", "Valor errado", None, 0)
    assert api.ok("post", f"{url}/reject", {"reason": "Outra vez"})["rejection_reason"] == "Valor errado"
    other = _second_admin(client, api, org_a)
    _code(other.post(f"{url}/approve"), 409, "accounts.settlement_state")
    _code(api.post(f"/accounts/settlements/{pending['id']}/reverse", {"reason": "Nada"}), 409, "accounts.settlement_state")
    with session_factory() as db:
        assert db.get(OpenItem, item).settled_amount == 0
    st = api.ok("get", f"/accounts/statement?party_id={base['supplier']['id']}&kind=payable")["currencies"][0]
    assert len(st["lines"]) == 1  # só a factura

    paid = api.ok("post", "/accounts/payments", body, 201)  # pode registar-se de novo, e aprovar
    other.ok("post", f"/accounts/payments/{paid['id']}/approve")
    _code(api.post(f"/accounts/payments/{paid['id']}/reject", {"reason": "Tarde"}), 409, "accounts.settlement_state")


def test_receipt_email_only_after_commit(api, base, client, monkeypatch, session_factory):  # noqa: F811
    sent = []

    def fake(to, *args):
        with session_factory() as db:  # outra ligação já tem de ver o recibo gravado
            sent.append((to, db.query(accounts.Settlement).count()))
        return True

    monkeypatch.setattr(email, "send_email", fake)
    api.ok("patch", f"/customers/{base['customer']['id']}", {"email": "cliente@example.com"})
    body = {"party_id": base["customer"]["id"], "amount": "10"}
    original = accounts._log

    def broken(*args, **kwargs):
        raise RuntimeError("falha depois de preparar o email")

    monkeypatch.setattr(accounts, "_log", broken)
    with pytest.raises(RuntimeError):
        api.post("/accounts/receipts", body)
    assert sent == []

    monkeypatch.setattr(accounts, "_log", original)
    api.ok("post", "/accounts/receipts", body, 201)
    assert sent == [("cliente@example.com", 1)]

    monkeypatch.setattr(email, "send_email", broken)  # falha no email não desfaz nem esconde o recibo
    api.ok("post", "/accounts/receipts", body, 201)


def test_idempotency_key_belongs_to_the_user(api, base, client, org_a):  # noqa: F811
    other = _second_admin(client, api, org_a)

    def send(who, code, path="customers", **headers):
        return client.post(f"/api/v1/{path}", json={"code": code, "name": "Cliente"},
                           headers={**who.h, "Idempotency-Key": "mesma", **headers})

    first = send(api, "X1")
    theirs = send(other, "X2")
    assert theirs.status_code == 201 and theirs.json()["code"] == "X2"  # não recebe a resposta de outra pessoa
    renewed = login(client, org_a["admin_email"])  # sessão nova, mesma pessoa: continua a repetir
    again = send(api, "X1", **renewed)
    assert again.headers.get("x-idempotent-replay") == "true" and again.json()["id"] == first.json()["id"]
    _code(send(api, "X1", "salespersons"), 422, "idempotency.key_reused")
    anonymous = client.post("/api/v1/customers", json={}, headers={"X-Company-Id": org_a["company_id"],
                                                                   "Idempotency-Key": "mesma"})
    assert anonymous.status_code == 401
