"""O estado da factura reflecte a liquidação em Contas Correntes (§4.4)."""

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
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um", "payment_terms_days": 30}, 201)
    goods = api.ok("post", "/items", {"code": "A1", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"}, 201)
    ft = api.ok("post", "/series", {"doc_type": "FT", "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
    return {"taxes": taxes, "units": units, "customer": customer, "goods": goods, "ft": ft}


def issue_invoice(api, base):
    doc = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": base["ft"], "customer_id": base["customer"]["id"],
                 "lines": [{"item_id": base["goods"]["id"], "quantity": "1", "unit_price": "1000"}]}, 201)
    return api.ok("post", f"/sales/documents/{doc['id']}/issue")


def open_item(api, base):
    return api.ok("get", f"/accounts/open-items?kind=receivable&party_id={base['customer']['id']}")["items"][0]


def receipt(api, base, amount, open_item_id):
    api.ok("post", "/accounts/receipts", {"party_id": base["customer"]["id"], "amount": amount,
           "allocations": [{"open_item_id": open_item_id, "amount": amount}]}, 201)


def test_invoice_status_follows_receipts(api, base):
    doc = issue_invoice(api, base)
    assert doc["status"] == "issued"
    item = open_item(api, base)
    assert D(item["original_amount"]) == D("1140.00")

    receipt(api, base, "500.00", item["id"])  # parcial
    assert api.ok("get", f"/sales/documents/{doc['id']}")["status"] == "partially_liquidated"

    receipt(api, base, "640.00", item["id"])  # resto → liquidada
    assert api.ok("get", f"/sales/documents/{doc['id']}")["status"] == "liquidated"


def test_liquidated_invoice_still_creditable(api, base):
    doc = issue_invoice(api, base)
    item = open_item(api, base)
    receipt(api, base, "1140.00", item["id"])
    assert api.ok("get", f"/sales/documents/{doc['id']}")["status"] == "liquidated"

    nc_series = api.ok("post", "/series", {"doc_type": "NC", "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
    nc = api.ok("post", f"/sales/documents/{doc['id']}/convert",
                {"target_type": "NC", "series_id": nc_series, "reason": "Devolução parcial",
                 "lines": [{"source_line_id": doc["lines"][0]["id"], "quantity": "1"}]}, 201)
    nc = api.ok("post", f"/sales/documents/{nc['id']}/issue")
    assert nc["doc_number"] == f"NC A{YEAR}/1"
