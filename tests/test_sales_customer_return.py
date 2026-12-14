"""Devolução de cliente (§4.4): fluxo Solicitada→Aprovada→Recebida→Inspeccionada→Creditada."""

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
    series = {t: api.ok("post", "/series", {"doc_type": t, "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
              for t in ("FT", "NC")}
    wh = {w["code"]: w for w in api.ok("get", "/inventory/warehouses")}
    return {"taxes": taxes, "customer": customer, "goods": goods, "series": series, "wh": wh}


def receive(api, wid, iid, qty="100", cost="600"):
    mov = api.ok("post", "/inventory/movements", {"movement_type": "in", "warehouse_id": wid,
                 "lines": [{"item_id": iid, "quantity": qty, "unit_cost": cost}]}, 201)
    api.ok("post", f"/inventory/movements/{mov['id']}/confirm")


def stock_qty(api, wid, iid):
    rows = api.ok("get", f"/inventory/stock?warehouse_id={wid}&item_id={iid}")
    return D(rows[0]["quantity"]) if rows else D(0)


def invoice(api, base, qty="10"):
    ft = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": base["series"]["FT"],
                "customer_id": base["customer"]["id"],
                "lines": [{"item_id": base["goods"]["id"], "quantity": qty, "unit_price": "1000"}]}, 201)
    return api.ok("post", f"/sales/documents/{ft['id']}/issue")


def test_full_return_flow_credits_and_restocks(api, base):
    principal = base["wh"]["PRINCIPAL"]["id"]
    receive(api, principal, base["goods"]["id"], "100")
    ft = invoice(api, base, "10")
    ft_line = ft["lines"][0]["id"]

    ret = api.ok("post", "/sales/returns", {"source_document_id": ft["id"], "reason": "Produto com defeito",
                 "lines": [{"source_line_id": ft_line, "quantity": "4"}]}, 201)
    assert ret["status"] == "requested" and ret["doc_number"].startswith("DVC")
    rid, rline = ret["id"], ret["lines"][0]["id"]

    assert api.ok("post", f"/sales/returns/{rid}/approve")["status"] == "approved"
    assert api.ok("post", f"/sales/returns/{rid}/receive")["status"] == "received"

    # inspecção: aceita 3 de 4 → stock sobe 3
    insp = api.ok("post", f"/sales/returns/{rid}/inspect", {"lines": [{"line_id": rline, "accepted_quantity": "3"}]})
    assert insp["status"] == "inspected"
    assert stock_qty(api, principal, base["goods"]["id"]) == 103

    # crédito: gera NC das 3 aceites
    cred = api.ok("post", f"/sales/returns/{rid}/credit", {"series_id": base["series"]["NC"]})
    assert cred["status"] == "credited" and cred["credit_note_id"]
    nc = api.ok("get", f"/sales/documents/{cred['credit_note_id']}")
    assert nc["doc_type"] == "NC" and nc["status"] == "issued"
    assert D(nc["lines"][0]["quantity"]) == 3

    # a factura passa a ter 3 unidades creditadas na linha
    ft2 = api.ok("get", f"/sales/documents/{ft['id']}")
    assert D(ft2["lines"][0]["qty_credited"]) == 3


def test_return_cannot_exceed_invoiced(api, base):
    receive(api, base["wh"]["PRINCIPAL"]["id"], base["goods"]["id"], "100")
    ft = invoice(api, base, "5")
    r = api.post("/sales/returns", {"source_document_id": ft["id"], "reason": "A mais",
                 "lines": [{"source_line_id": ft["lines"][0]["id"], "quantity": "9"}]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "sales.return_exceeds"


def test_cancel_only_before_inspection(api, base):
    receive(api, base["wh"]["PRINCIPAL"]["id"], base["goods"]["id"], "100")
    ft = invoice(api, base, "6")
    ft_line = ft["lines"][0]["id"]

    # antes da inspecção pode anular
    ret = api.ok("post", "/sales/returns", {"source_document_id": ft["id"], "reason": "Enganou-se",
                 "lines": [{"source_line_id": ft_line, "quantity": "2"}]}, 201)
    api.ok("post", f"/sales/returns/{ret['id']}/approve")
    assert api.ok("post", f"/sales/returns/{ret['id']}/cancel", {"reason": "Cliente desistiu"})["status"] == "cancelled"

    # depois da inspecção já não
    ret2 = api.ok("post", "/sales/returns", {"source_document_id": ft["id"], "reason": "Defeito",
                  "lines": [{"source_line_id": ft_line, "quantity": "2"}]}, 201)
    api.ok("post", f"/sales/returns/{ret2['id']}/approve")
    api.ok("post", f"/sales/returns/{ret2['id']}/receive")
    api.ok("post", f"/sales/returns/{ret2['id']}/inspect", {"lines": []})  # aceita tudo
    r = api.post(f"/sales/returns/{ret2['id']}/cancel", {"reason": "Tarde demais"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "sales.return_state"
