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
def setup(api):
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    item = api.ok("post", "/items", {"code": "A001", "description": "Cadeira", "unit_id": units["UN"],
                                     "tax_code_id": taxes["IVA14"], "sale_price": "1000"}, 201)
    supplier = api.ok("post", "/purchasing/suppliers", {"code": "F001", "legal_name": "Fornecedor"}, 201)
    principal = {w["code"]: w["id"] for w in api.ok("get", "/inventory/warehouses")}["PRINCIPAL"]
    mov = api.ok("post", "/inventory/movements", {"movement_type": "in", "warehouse_id": principal,
                 "lines": [{"item_id": item["id"], "quantity": "10", "unit_cost": "500"}]}, 201)
    api.ok("post", f"/inventory/movements/{mov['id']}/confirm")
    # factura de fornecedor validada: cria a dívida (5000 base + 700 IVA = 5700)
    inv = api.ok("post", "/purchasing/invoices", {"supplier_id": supplier["id"], "supplier_invoice_number": "FT-1",
                 "lines": [{"item_id": item["id"], "quantity": "10", "unit_price": "500",
                            "tax_code_id": taxes["IVA14"]}]}, 201)
    api.ok("post", f"/purchasing/invoices/{inv['id']}/validate")
    return {"item": item, "supplier": supplier, "principal": principal, "iva14": taxes["IVA14"]}


def _stock(api, setup):
    return api.ok("get", f"/inventory/stock?warehouse_id={setup['principal']}&item_id={setup['item']['id']}")[0]


def _payable(api, supplier_id):
    rows = api.ok("get", "/accounts/balances?kind=payable")
    return next((D(r["balance"]) for r in rows if r["party_id"] == supplier_id), D(0))


def test_return_reduces_stock_and_payable(api, setup):
    assert _payable(api, setup["supplier"]["id"]) == D("5700")
    ret = api.ok("post", "/purchasing/returns", {"supplier_id": setup["supplier"]["id"],
                 "lines": [{"item_id": setup["item"]["id"], "quantity": "3", "unit_price": "500",
                            "tax_code_id": setup["iva14"]}]}, 201)
    assert ret["status"] == "draft" and D(ret["total"]) == D("1710")  # 1500 + 210
    confirmed = api.ok("post", f"/purchasing/returns/{ret['id']}/confirm")
    assert confirmed["status"] == "confirmed" and confirmed["doc_number"] and confirmed["stock_movement_id"]
    assert D(_stock(api, setup)["quantity"]) == 7              # 10 - 3
    assert _payable(api, setup["supplier"]["id"]) == D("3990")  # 5700 - 1710


def test_return_accounting_entry(api, setup):
    ret = api.ok("post", "/purchasing/returns", {"supplier_id": setup["supplier"]["id"],
                 "lines": [{"item_id": setup["item"]["id"], "quantity": "2", "unit_price": "500",
                            "tax_code_id": setup["iva14"]}]}, 201)
    api.ok("post", f"/purchasing/returns/{ret['id']}/confirm")
    api.ok("post", "/accounting/sync")
    entries = api.ok("get", "/accounting/entries")["items"]
    dev = [e for e in entries if e["description"].startswith("Devolução a fornecedor")]
    assert dev, entries
    assert D(dev[0]["total_debit"]) == D(dev[0]["total_credit"]) > 0


def test_return_blocks_when_stock_insufficient(api, setup):
    ret = api.ok("post", "/purchasing/returns", {"supplier_id": setup["supplier"]["id"],
                 "lines": [{"item_id": setup["item"]["id"], "quantity": "100", "unit_price": "500",
                            "tax_code_id": setup["iva14"]}]}, 201)
    r = api.post(f"/purchasing/returns/{ret['id']}/confirm")
    assert r.status_code == 409 and r.json()["error"]["code"] == "inventory.insufficient_stock", r.text
