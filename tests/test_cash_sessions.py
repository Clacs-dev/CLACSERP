"""Sessões de caixa: abertura, reforço, sangria, conferência e fecho (doc. mestre §6.4)."""

from decimal import Decimal

import pytest

from app.services import treasury
from tests.test_concurrency import _conflict, interleave
from tests.test_treasury import _account, _balance, api  # noqa: F401 — fixture partilhada

D = Decimal


def _code(response, status, code):
    assert response.status_code == status and response.json()["error"]["code"] == code, response.text


@pytest.fixture()
def cash(api):  # noqa: F811
    return _account(api, "CAIXA", "cash", "1000")


def _open(api, cash, amount="1000"):  # noqa: F811
    return api.ok("post", "/treasury/cash-sessions", {"account_id": cash["id"], "opening_amount": amount}, 201)


def _move(api, account, direction, amount):  # noqa: F811
    mov = api.ok("post", "/treasury/movements", {"account_id": account["id"], "direction": direction, "amount": amount}, 201)
    return api.post(f"/treasury/movements/{mov['id']}/confirm")


def test_full_session_with_shortage(api, cash):  # noqa: F811
    bank = _account(api, "BANCO", "bank", "5000")
    url = f"/treasury/cash-sessions/{_open(api, cash)['id']}"
    assert _move(api, cash, "in", "300").status_code == 200
    api.ok("post", f"{url}/reinforce", {"other_account_id": bank["id"], "amount": "200"}, 201)
    api.ok("post", f"{url}/withdraw", {"other_account_id": bank["id"], "amount": "700"}, 201)
    s = api.ok("get", url)
    assert (D(s["total_in"]), D(s["total_out"]), D(s["expected_amount"])) == (500, 700, 800)
    assert _balance(api, bank["id"]) == 5500

    _code(api.post(f"{url}/close", {}), 409, "treasury.session_state")  # fechar sem contar
    s = api.ok("post", f"{url}/count", {"denominations": [{"value": "500", "quantity": 1}, {"value": "50", "quantity": 5}]})
    assert s["status"] == "counting" and D(s["counted_amount"]) == 750 and D(s["difference"]) == -50
    _code(_move(api, cash, "in", "10"), 409, "treasury.cash_counting")
    _code(api.post(f"{url}/close", {"reason": "  "}), 422, "treasury.reason_required")

    s = api.ok("post", f"{url}/close", {"reason": "Troco mal dado"})
    assert s["status"] == "closed" and _balance(api, cash["id"]) == 750
    assert D(s["expected_amount"]) == 800 and D(s["total_out"]) == 700  # o acerto não conta como saída
    mov = api.ok("get", f"/treasury/movements/{s['difference_movement_id']}")
    assert mov["category"] == "cash_difference" and mov["direction"] == -1 and D(mov["amount"]) == 50
    assert api.ok("post", f"{url}/close", {})["status"] == "closed" and _balance(api, cash["id"]) == 750  # idempotente
    _code(api.post(f"{url}/count", {"counted_amount": "1"}), 409, "treasury.session_state")
    _open(api, cash, "750")  # a sessão seguinte começa com o que ficou


def test_exact_and_surplus(api, cash):  # noqa: F811
    url = f"/treasury/cash-sessions/{_open(api, cash)['id']}"
    api.ok("post", f"{url}/count", {"counted_amount": "1000"})
    s = api.ok("post", f"{url}/close", {})
    assert s["difference_movement_id"] is None and D(s["difference"]) == 0
    url = f"/treasury/cash-sessions/{_open(api, cash)['id']}"
    api.ok("post", f"{url}/count", {"counted_amount": "1020"})
    api.ok("post", f"{url}/close", {"reason": "Sobra"})
    assert _balance(api, cash["id"]) == 1020


def test_opening_rules(api, cash):  # noqa: F811
    bank = _account(api, "BANCO", "bank")
    post = lambda acc, amount: api.post("/treasury/cash-sessions", {"account_id": acc["id"], "opening_amount": amount})  # noqa: E731
    _code(post(bank, "0"), 422, "treasury.not_cash")
    _code(post(cash, "900"), 409, "treasury.opening_mismatch")
    _open(api, cash)
    _code(post(cash, "1000"), 409, "treasury.session_active")


def test_count_must_agree_with_denominations_and_can_be_abandoned(api, cash):  # noqa: F811
    url = f"/treasury/cash-sessions/{_open(api, cash)['id']}"
    _code(api.post(f"{url}/count", {}), 422, "treasury.count_required")
    _code(api.post(f"{url}/count", {"counted_amount": "900", "denominations": [{"value": "1000", "quantity": 1}]}),
          422, "treasury.count_mismatch")
    api.ok("post", f"{url}/count", {"counted_amount": "900"})
    s = api.ok("post", f"{url}/resume")
    assert s["status"] == "open" and s["counted_amount"] is None and D(s["difference"]) == 0
    assert _move(api, cash, "in", "10").status_code == 200


def test_requires_session_blocks_closed_cash(api, cash):  # noqa: F811
    assert _move(api, cash, "in", "10").status_code == 200  # por omissão não obriga
    body = {"code": "CAIXA", "name": "Caixa", "account_type": "cash"}
    patch = lambda extra: api.c.patch(f"/api/v1/treasury/accounts/{cash['id']}", json={**body, **extra}, headers=api.h)  # noqa: E731
    assert patch({"requires_session": True}).json()["requires_session"] is True
    assert patch({}).json()["requires_session"] is True  # omitir não desliga o controlo
    _code(_move(api, cash, "in", "10"), 409, "treasury.cash_closed")
    _open(api, cash, "1010")
    assert _move(api, cash, "in", "10").status_code == 200
    _code(patch({"status": "inactive"}), 409, "treasury.session_active")


def test_movement_during_count_is_never_lost(api, cash, monkeypatch):  # noqa: F811
    """O movimento viu a caixa aberta, mas a conferência entrou a meio: tem de falhar um dos dois."""
    url = f"/treasury/cash-sessions/{_open(api, cash)['id']}"
    other = interleave(monkeypatch, treasury, "_num", lambda: api.post(f"{url}/count", {"counted_amount": "1000"}))
    # o rascunho não numera, por isso a conferência entra durante a confirmação
    _conflict(_move(api, cash, "in", "10"))
    assert other[0].status_code == 200 and _balance(api, cash["id"]) == 1000


def test_cash_isolation_between_companies(api, cash, client, org_b):  # noqa: F811
    from tests.conftest import login
    sid = _open(api, cash)["id"]
    headers = {**login(client, org_b["admin_email"]), "X-Company-Id": org_b["company_id"]}
    assert client.get(f"/api/v1/treasury/cash-sessions/{sid}", headers=headers).status_code == 404
