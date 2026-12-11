"""Armazém escolhido no documento de venda (§4.2): reserva e baixa saem desse armazém."""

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


@pytest.fixture()
def base(api):
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um"}, 201)
    goods = api.ok("post", "/items", {"code": "A1", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"}, 201)
    s = {t: api.ok("post", "/series", {"doc_type": t, "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
         for t in ("ECL", "GR", "FT")}
    wh = {w["code"]: w for w in api.ok("get", "/inventory/warehouses")}
    return {"taxes": taxes, "units": units, "customer": customer, "goods": goods, "series": s, "wh": wh}


def receive(api, wid, item_id, qty="50", cost="600"):
    mov = api.ok("post", "/inventory/movements", {"movement_type": "in", "warehouse_id": wid,
                 "lines": [{"item_id": item_id, "quantity": qty, "unit_cost": cost}]}, 201)
    api.ok("post", f"/inventory/movements/{mov['id']}/confirm")


def stock(api, wid, iid):
    rows = api.ok("get", f"/inventory/stock?warehouse_id={wid}&item_id={iid}")
    return rows[0] if rows else None


def test_sale_reserves_and_dispatches_from_document_warehouse(api, base):
    loja = api.ok("post", "/inventory/warehouses", {"code": "LOJA", "name": "Loja"}, 201)["id"]
    principal = base["wh"]["PRINCIPAL"]["id"]
    goods = base["goods"]["id"]
    receive(api, loja, goods, "50")
    receive(api, principal, goods, "50")

    ecl = api.ok("post", "/sales/documents", {"doc_type": "ECL", "series_id": base["series"]["ECL"],
                 "customer_id": base["customer"]["id"], "warehouse_id": loja,
                 "lines": [{"item_id": goods, "quantity": "4"}]}, 201)
    assert ecl["warehouse_id"] == loja
    api.ok("post", f"/sales/documents/{ecl['id']}/issue")
    assert D(stock(api, loja, goods)["reserved"]) == 4      # reservado na LOJA
    assert D(stock(api, principal, goods)["reserved"]) == 0  # principal intacto

    gr = api.ok("post", f"/sales/documents/{ecl['id']}/convert", {"target_type": "GR", "series_id": base["series"]["GR"]}, 201)
    assert gr["warehouse_id"] == loja  # a guia herda o armazém da encomenda
    api.ok("post", f"/sales/documents/{gr['id']}/issue")
    assert D(stock(api, loja, goods)["quantity"]) == 46       # baixa saiu da LOJA (50 - 4)
    assert D(stock(api, principal, goods)["quantity"]) == 50  # principal inalterado


def test_transit_or_unknown_warehouse_rejected(api, base):
    transito = base["wh"]["TRANSITO"]["id"]
    line = [{"item_id": base["goods"]["id"], "quantity": "1"}]
    r = api.post("/sales/documents", {"doc_type": "FT", "series_id": base["series"]["FT"],
                 "customer_id": base["customer"]["id"], "warehouse_id": transito, "lines": line})
    assert r.status_code == 422 and r.json()["error"]["code"] == "inventory.warehouse_transit"

    r = api.post("/sales/documents", {"doc_type": "FT", "series_id": base["series"]["FT"],
                 "customer_id": base["customer"]["id"], "warehouse_id": "nao-existe", "lines": line})
    assert r.status_code == 422 and r.json()["error"]["field"] == "warehouse_id"
