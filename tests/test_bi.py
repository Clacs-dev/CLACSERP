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
def with_sale(api):
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    goods = api.ok("post", "/items", {"code": "A001", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"}, 201)
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um", "payment_terms_days": 30}, 201)
    ft = api.ok("post", "/series", {"doc_type": "FT", "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
    doc = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": ft, "customer_id": customer["id"],
                 "lines": [{"item_id": goods["id"], "quantity": "10", "unit_price": "1000"}]}, 201)
    api.ok("post", f"/sales/documents/{doc['id']}/issue")
    return {"customer": customer}


def test_dashboard(api, with_sale):
    d = api.ok("get", "/bi/dashboard")
    assert d["year"] == YEAR
    assert d["sales"]["documents"] == 1 and D(str(d["sales"]["net_total"])) == D("11400")
    assert D(str(d["receivables"]["open"])) == D("11400")


def test_sales_monthly(api, with_sale):
    s = api.ok("get", f"/bi/sales-monthly?year={YEAR}")
    assert len(s["months"]) == 12
    this_month = next(m for m in s["months"] if m["month"] == today().month)
    assert D(str(this_month["total"])) == D("11400")


def test_events_view(api, with_sale):
    ev = api.ok("get", "/bi/events")
    assert any(e["event_type"] == "SalesInvoiceIssued" for e in ev)


def test_csv_export(api, with_sale):
    datasets = api.ok("get", "/bi/export/datasets")
    assert "customers" in datasets
    r = api.get("/bi/export/customers.csv")
    assert r.status_code == 200 and "text/csv" in r.headers["content-type"]
    assert "C001" in r.text and "Cliente Um" in r.text
    assert api.get("/bi/export/nope.csv").status_code == 404
