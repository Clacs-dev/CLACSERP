"""Contactos, contas bancárias e avaliação de fornecedores; pedidos de cotação por email."""

import io
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from app.core.clock import today
from app.services import email, quotations
from tests.conftest import PASSWORD, login
from tests.test_purchasing import Api
from tests.test_quotations import RFQ, _quote, _sent, api, setup, suppliers  # noqa: F401

D = Decimal


def _iban(bban, country="AO"):
    digits = "".join(str(int(c, 36)) for c in f"{bban}{country}00")
    return f"{country}{98 - int(digits) % 97:02d}{bban}"


GOOD = _iban("004400006729503010102")


def test_contacts_keep_one_primary(api, setup):  # noqa: F811
    url = f"/purchasing/suppliers/{setup['supplier']['id']}/contacts"
    ana = api.ok("post", url, {"name": "Ana", "email": "ana@example.com"}, 201)
    assert ana["is_primary"] is True
    rui = api.ok("post", url, {"name": "Rui", "is_primary": True}, 201)
    assert [c["is_primary"] for c in api.ok("get", url)] == [False, True]
    assert api.post(url, {"name": "Eva", "receives_quotations": True}).json()["error"]["code"] == "purchasing.contact_email"
    assert api.c.delete(f"/api/v1{url}/{rui['id']}", headers=api.h).status_code == 204
    assert [(c["name"], c["is_primary"]) for c in api.ok("get", url)] == [("Ana", True)]
    other = api.ok("post", "/purchasing/suppliers", {"code": "F009", "legal_name": "Outro"}, 201)
    r = api.c.put(f"/api/v1/purchasing/suppliers/{other['id']}/contacts/{ana['id']}", json={"name": "Xana"}, headers=api.h)
    assert r.status_code == 404


def test_bank_account_checks_iban_and_permission(client, api, setup):  # noqa: F811
    url = f"/purchasing/suppliers/{setup['supplier']['id']}/bank-accounts"
    spaced = " ".join(GOOD[i:i + 4] for i in range(0, 25, 4)).lower()
    account = api.ok("post", url, {"bank_name": "Banco Um", "iban": spaced}, 201)
    assert account["iban"] == GOOD and account["currency"] == "AOA" and account["is_primary"]
    wrong = GOOD[:-1] + str((int(GOOD[-1]) + 1) % 10)
    for bad in (wrong, GOOD[:-2], "AO06"):
        assert api.post(url, {"bank_name": "Banco Um", "iban": bad}).json()["error"]["code"] == "purchasing.iban"
    assert api.post(url, {"bank_name": "Banco Um"}).status_code == 422

    roles = {r["code"]: r["id"] for r in api.ok("get", "/roles")}
    for code, expected in (("purchasing", 403), ("finance", 201)):
        mail = f"{code}@example.com"
        new = api.ok("post", "/users", {"email": mail, "full_name": code, "password": PASSWORD}, 201)
        api.ok("post", f"/users/{new['id']}/assignments",
               {"company_id": api.h["X-Company-Id"], "role_id": roles[code]}, 201)
        user = Api(client, {**login(client, mail), "X-Company-Id": api.h["X-Company-Id"]})
        assert user.post(url, {"bank_name": "Banco Dois", "iban": GOOD}).status_code == expected
        assert user.get(url).status_code == 200


def _receive(api, setup, expected, returned=None):  # noqa: F811
    order = api.ok("post", "/purchasing/orders", {
        "supplier_id": setup["supplier"]["id"], "warehouse_id": setup["principal"],
        "order_date": (today() - timedelta(days=9)).isoformat(), "expected_date": (today() + timedelta(days=expected)).isoformat(),
        "lines": [{"item_id": setup["goods"]["id"], "quantity": "10", "unit_price": "100"}]}, 201)
    api.ok("post", f"/purchasing/orders/{order['id']}/issue")
    receipt = api.ok("post", f"/purchasing/orders/{order['id']}/receipts", {
        "lines": [{"order_line_id": order["lines"][0]["id"], "quantity": "10"}]}, 201)
    api.ok("post", f"/purchasing/receipts/{receipt['id']}/confirm")


def test_performance_feeds_evaluation_and_quotation(api, setup, suppliers):  # noqa: F811
    url = f"/purchasing/suppliers/{setup['supplier']['id']}"
    empty = api.ok("get", f"{url}/performance")
    assert empty["delivery_score"] is None and empty["quality_score"] is None
    assert api.post(f"{url}/evaluations", {}).json()["error"]["code"] == "purchasing.evaluation_empty"

    _receive(api, setup, 0)
    _receive(api, setup, -4)
    ret = api.ok("post", "/purchasing/returns", {"supplier_id": setup["supplier"]["id"], "warehouse_id": setup["principal"],
                 "reason": "Defeito", "lines": [{"item_id": setup["goods"]["id"], "quantity": "2", "unit_price": "100"}]}, 201)
    api.ok("post", f"/purchasing/returns/{ret['id']}/confirm")
    period = f"?date_from={(today() - timedelta(days=30)).isoformat()}"
    p = api.ok("get", f"{url}/performance{period}")
    assert (p["receipts_on_time"], p["receipts_late"], D(p["average_days_late"])) == (1, 1, D(4))
    assert D(p["delivery_score"]) == 50 and D(p["quality_score"]) == 90

    ev = api.ok("post", f"{url}/evaluations", {"service_score": "70"}, 201)
    assert D(ev["score"]) == 70  # (50 + 90 + 70) / 3
    rfq = _sent(api, setup, suppliers)
    assert D(_quote(api, rfq, suppliers[0], "500")["history_score"]) == 70
    assert _quote(api, rfq, suppliers[1], "500")["history_score"] is None


@pytest.fixture()
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(email, "send_email", lambda to, subject, body, attachments=None, reply_to=None:
                        sent.append(SimpleNamespace(to=to, subject=subject, body=body, files=attachments, reply_to=reply_to)))
    monkeypatch.setattr(quotations, "get_settings", lambda: SimpleNamespace(smtp_configured=True))
    return sent


def test_quotation_request_by_email(api, setup, suppliers, outbox):  # noqa: F811
    api.ok("patch", "/companies/current", {"email": "compras@example.com"})
    rfq = _sent(api, setup, suppliers, terms="Pagamento a <30> dias & entrega")
    url = f"{RFQ}/{rfq['id']}/email"
    assert api.post(url, {}).json()["error"]["code"] == "purchasing.rfq_no_email"
    for sid, names in zip(suppliers, (["um@example.com", "dois@example.com"], ["tres@example.com"])):
        for name in names:
            api.ok("post", f"/purchasing/suppliers/{sid}/contacts", {"name": "Vendas", "email": name, "receives_quotations": True}, 201)
    assert outbox == []  # nada saiu enquanto faltava um email

    done = api.ok("post", url, {})
    assert sorted(m.to for m in outbox) == ["dois@example.com", "tres@example.com", "um@example.com"]
    assert all(s["emailed_at"] for s in done["suppliers"]) and outbox[0].reply_to == "compras@example.com"
    name, content, _ = outbox[0].files[0]
    text = PdfReader(io.BytesIO(content)).pages[0].extract_text()
    assert name.endswith(".pdf") and rfq["doc_number"] in text and "Cadeira" in text and "<30> dias & entrega" in text
    assert "Fornecedor" not in text + outbox[0].body  # não revela quem mais foi convidado

    assert api.post(url, {}).json()["error"]["code"] == "purchasing.rfq_nobody_to_email"
    api.ok("post", url, {"supplier_ids": [suppliers[1]]})  # reenvio pedido de propósito
    assert len(outbox) == 4 and outbox[-1].to == "tres@example.com"


def test_email_needs_server_and_open_request(api, setup, suppliers):  # noqa: F811
    draft = api.ok("post", RFQ, {"deadline": today().isoformat(), "supplier_ids": suppliers,
                                 "lines": [{"item_id": setup["goods"]["id"], "quantity": "1"}]}, 201)
    assert api.post(f"{RFQ}/{draft['id']}/email", {}).json()["error"]["code"] == "purchasing.rfq_state"
    api.ok("post", f"{RFQ}/{draft['id']}/send")
    assert api.post(f"{RFQ}/{draft['id']}/email", {}).json()["error"]["code"] == "email.not_configured"
