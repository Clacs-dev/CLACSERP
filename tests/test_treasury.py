from decimal import Decimal

import pytest

from app.core.clock import today
from tests.conftest import login

YEAR = today().year
D = Decimal


class Api:
    def __init__(self, client, headers):
        self.c, self.h = client, headers

    def get(self, url):
        return self.c.get(f"/api/v1{url}", headers=self.h)

    def post(self, url, json=None):
        return self.c.post(f"/api/v1{url}", json=json, headers=self.h)

    def ok(self, method, url, json=None, code=None):
        r = self.get(url) if method == "get" else getattr(self, method)(url, json)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


def _account(api, code="BANCO", type_="bank", opening="0"):
    return api.ok("post", "/treasury/accounts",
                  {"code": code, "name": code.title(), "account_type": type_, "opening_balance": opening}, 201)


def _balance(api, account_id):
    return D(api.ok("get", f"/treasury/accounts/{account_id}")["current_balance"])


# ---------------------------------------------------------------------------
# Contas e movimentos
# ---------------------------------------------------------------------------
def test_account_crud(api):
    acc = _account(api, "BANCO", "bank", "1000")
    assert D(acc["current_balance"]) == 1000
    assert api.post("/treasury/accounts", {"code": "BANCO", "name": "x", "account_type": "bank"}).status_code == 409


def test_movement_confirm_updates_balance(api):
    acc = _account(api, "CAIXA", "cash", "0")
    mov = api.ok("post", "/treasury/movements",
                 {"account_id": acc["id"], "direction": "in", "amount": "500", "description": "Fundo"}, 201)
    assert mov["status"] == "draft" and _balance(api, acc["id"]) == 0  # rascunho não afecta o saldo
    confirmed = api.ok("post", f"/treasury/movements/{mov['id']}/confirm")
    assert confirmed["status"] == "confirmed" and _balance(api, acc["id"]) == 500
    rec = api.ok("post", f"/treasury/movements/{mov['id']}/reconcile")
    assert rec["status"] == "reconciled"


def test_cash_cannot_go_negative(api):
    acc = _account(api, "CAIXA", "cash", "100")
    mov = api.ok("post", "/treasury/movements", {"account_id": acc["id"], "direction": "out", "amount": "200"}, 201)
    r = api.post(f"/treasury/movements/{mov['id']}/confirm")
    assert r.status_code == 409 and r.json()["error"]["code"] == "treasury.insufficient_funds"


def test_transfer_moves_money_with_fee(api):
    banco = _account(api, "BANCO", "bank", "10000")
    caixa = _account(api, "CAIXA", "cash", "0")
    t = api.ok("post", "/treasury/transfers",
               {"source_account_id": banco["id"], "dest_account_id": caixa["id"], "amount": "2000", "fee": "50"}, 201)
    api.ok("post", f"/treasury/transfers/{t['id']}/execute")
    assert _balance(api, banco["id"]) == D("7950")   # 10000 - 2000 - 50 de encargos
    assert _balance(api, caixa["id"]) == D("2000")
    pos = {p["currency"]: p for p in api.ok("get", "/treasury/position")}
    assert D(pos["AOA"]["balance"]) == D("9950") and pos["AOA"]["accounts"] == 2


# ---------------------------------------------------------------------------
# Integração com Contas Correntes
# ---------------------------------------------------------------------------
def test_receipt_posts_to_treasury(api):
    banco = _account(api, "BANCO", "bank", "0")
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    goods = api.ok("post", "/items", {"code": "A001", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"}, 201)
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um", "payment_terms_days": 30}, 201)
    ft = api.ok("post", "/series", {"doc_type": "FT", "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
    doc = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": ft, "customer_id": customer["id"],
                 "lines": [{"item_id": goods["id"], "quantity": "10", "unit_price": "1000"}]}, 201)
    api.ok("post", f"/sales/documents/{doc['id']}/issue")
    item = api.ok("get", f"/accounts/open-items?kind=receivable&party_id={customer['id']}")["items"][0]

    # recebimento com conta de tesouraria: o dinheiro entra no banco
    api.ok("post", "/accounts/receipts", {"party_id": customer["id"], "amount": "11400.00", "account_id": banco["id"],
           "allocations": [{"open_item_id": item["id"], "amount": "11400.00"}]}, 201)
    assert _balance(api, banco["id"]) == D("11400.00")
    movs = api.ok("get", f"/treasury/movements?account_id={banco['id']}")["items"]
    assert len(movs) == 1 and movs[0]["category"] == "receipt" and movs[0]["source_type"] == "settlement"
