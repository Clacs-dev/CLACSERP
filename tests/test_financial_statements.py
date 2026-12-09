from decimal import Decimal

import pytest

from tests.conftest import login

D = Decimal


class Api:
    def __init__(self, client, headers):
        self.c, self.h = client, headers

    def get(self, u):
        return self.c.get(f"/api/v1{u}", headers=self.h)

    def post(self, u, j=None):
        return self.c.post(f"/api/v1{u}", json=j, headers=self.h)

    def ok(self, method, u, j=None, code=None):
        r = self.get(u) if method == "get" else self.post(u, j)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


@pytest.fixture()
def book(api):
    return {a["code"]: a["id"] for a in api.ok("get", "/accounting/accounts")}, \
           {j["code"]: j["id"] for j in api.ok("get", "/accounting/journals")}


def _post(api, journal_id, lines):
    e = api.ok("post", "/accounting/entries", {"journal_id": journal_id, "description": "Teste", "lines": lines}, 201)
    api.ok("post", f"/accounting/entries/{e['id']}/post")


def test_financial_statements(api, book):
    acc, jrn = book
    # venda recebida no banco: Dr Depósitos 1000 / Cr Vendas 1000
    _post(api, jrn["OD"], [{"account_id": acc["12"], "debit": "1000"}, {"account_id": acc["71"], "credit": "1000"}])
    # compra a crédito: Dr Compras 400 / Cr Fornecedores 400
    _post(api, jrn["OD"], [{"account_id": acc["61"], "debit": "400"}, {"account_id": acc["32"], "credit": "400"}])

    fs = api.ok("get", "/accounting/financial-statements")
    dr = fs["income_statement"]
    bs = fs["balance_sheet"]

    assert D(dr["total_revenues"]) == 1000 and D(dr["total_expenses"]) == 400 and D(dr["net_result"]) == 600
    assert {l["account_code"] for l in dr["revenues"]} == {"71"}
    assert {l["account_code"] for l in dr["expenses"]} == {"61"}

    assert D(bs["total_assets"]) == 1000
    assert D(bs["total_liabilities"]) == 400 and D(bs["total_equity"]) == 0
    assert D(bs["result_for_period"]) == 600
    assert D(bs["total_liabilities_equity"]) == 1000 and bs["balanced"] is True
    assert {l["account_code"] for l in bs["assets"]} == {"12"}
    assert {l["account_code"] for l in bs["liabilities"]} == {"32"}


def test_statements_empty_is_balanced(api, book):
    fs = api.ok("get", "/accounting/financial-statements")
    assert D(fs["income_statement"]["net_result"]) == 0
    assert fs["balance_sheet"]["balanced"] is True
