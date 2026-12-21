from decimal import Decimal

import pytest

from tests.conftest import PASSWORD, login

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


@pytest.fixture()
def approver(client, api, org_a):
    """Segundo utilizador: quem conta não aprova o acerto (§12.2)."""
    api.ok("post", "/users", {"email": "gestor@a.example.com", "full_name": "Gestor de Armazém",
                              "password": PASSWORD, "is_tenant_admin": True}, 201)
    return Api(client, {**login(client, "gestor@a.example.com"), "X-Company-Id": org_a["company_id"]})


@pytest.fixture()
def setup(api):
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    goods = api.ok("post", "/items", {"code": "A001", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"}, 201)
    principal = {w["code"]: w["id"] for w in api.ok("get", "/inventory/warehouses")}["PRINCIPAL"]
    # entrada de 10 @ 600
    mov = api.ok("post", "/inventory/movements", {"movement_type": "in", "warehouse_id": principal,
                 "lines": [{"item_id": goods["id"], "quantity": "10", "unit_cost": "600"}]}, 201)
    api.ok("post", f"/inventory/movements/{mov['id']}/confirm")
    return {"goods": goods, "principal": principal}


def _stock(api, setup):
    return api.ok("get", f"/inventory/stock?warehouse_id={setup['principal']}&item_id={setup['goods']['id']}")[0]


def test_count_shortage_adjusts_stock(api, setup, approver):
    count = api.ok("post", "/inventory/counts", {"warehouse_id": setup["principal"]}, 201)
    assert len(count["lines"]) == 1 and D(count["lines"][0]["system_qty"]) == 10
    api.ok("post", f"/inventory/counts/{count['id']}/record",
           {"counts": [{"item_id": setup["goods"]["id"], "counted_qty": "8"}]})
    approved = approver.ok("post", f"/inventory/counts/{count['id']}/approve")
    assert approved["status"] == "approved" and approved["adjustment_movement_id"]
    bal = _stock(api, setup)
    assert D(bal["quantity"]) == 8 and D(bal["avg_cost"]) == 600   # quantidade acerta, custo médio mantém-se


def test_count_surplus_adjusts_stock(api, setup, approver):
    count = api.ok("post", "/inventory/counts", {"warehouse_id": setup["principal"]}, 201)
    api.ok("post", f"/inventory/counts/{count['id']}/record",
           {"counts": [{"item_id": setup["goods"]["id"], "counted_qty": "13"}]})
    approver.ok("post", f"/inventory/counts/{count['id']}/approve")
    assert D(_stock(api, setup)["quantity"]) == 13


def test_count_without_difference_creates_no_movement(api, setup):
    count = api.ok("post", "/inventory/counts", {"warehouse_id": setup["principal"]}, 201)
    api.ok("post", f"/inventory/counts/{count['id']}/record",
           {"counts": [{"item_id": setup["goods"]["id"], "counted_qty": "10"}]})
    approved = api.ok("post", f"/inventory/counts/{count['id']}/approve")
    assert approved["adjustment_movement_id"] is None and D(_stock(api, setup)["quantity"]) == 10


def test_cannot_record_after_approval(api, setup):
    count = api.ok("post", "/inventory/counts", {"warehouse_id": setup["principal"]}, 201)
    api.ok("post", f"/inventory/counts/{count['id']}/approve")
    r = api.post(f"/inventory/counts/{count['id']}/record",
                 {"counts": [{"item_id": setup["goods"]["id"], "counted_qty": "5"}]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "inventory.count_state"


def test_who_counts_cannot_approve_difference(api, setup, approver):
    count = api.ok("post", "/inventory/counts", {"warehouse_id": setup["principal"]}, 201)
    url = f"/inventory/counts/{count['id']}"
    entry = {"counts": [{"item_id": setup["goods"]["id"], "counted_qty": "8"}]}
    api.ok("post", f"{url}/record", entry)
    r = api.post(f"{url}/approve")
    assert r.status_code == 409 and r.json()["error"]["code"] == "inventory.segregation"
    assert D(_stock(api, setup)["quantity"]) == 10
    # se o segundo utilizador recontar, passa a ser ele quem não pode aprovar
    approver.ok("post", f"{url}/record", entry)
    assert approver.post(f"{url}/approve").json()["error"]["code"] == "inventory.segregation"
    assert api.ok("post", f"{url}/approve")["status"] == "approved"
    assert D(_stock(api, setup)["quantity"]) == 8


def test_recount_during_approval_blocks_stale_adjustment(api, setup, approver, monkeypatch):
    from app.services import inventory
    from tests.test_concurrency import interleave
    count = api.ok("post", "/inventory/counts", {"warehouse_id": setup["principal"]}, 201)
    url, item = f"/inventory/counts/{count['id']}", setup["goods"]["id"]
    api.ok("post", f"{url}/record", {"counts": [{"item_id": item, "counted_qty": "2"}]})
    other = interleave(monkeypatch, inventory, "allocate_number",
                       lambda: api.post(f"{url}/record", {"counts": [{"item_id": item, "counted_qty": "9"}]}))
    r = approver.post(f"{url}/approve")
    assert other[0].status_code == 200
    assert r.status_code == 409 and r.json()["error"]["code"] == "concurrency.conflict"
    assert D(_stock(api, setup)["quantity"]) == 10
