"""Centros de custo e projectos nas Vendas (§4.2) e dimensões no relatório/razão (§4.7)."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.clock import today
from app.models import JournalEntryLine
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


def invoice(api, base, cost_center_id=None, project_id=None):
    body = {"doc_type": "FT", "series_id": base["ft"], "customer_id": base["customer"]["id"],
            "lines": [{"item_id": base["goods"]["id"], "quantity": "1", "unit_price": "1000"}]}
    if cost_center_id:
        body["cost_center_id"] = cost_center_id
    if project_id:
        body["project_id"] = project_id
    return api.ok("post", "/sales/documents", body, 201)


def test_cost_center_and_project_crud(api, base):
    cc = api.ok("post", "/cost-centers", {"code": "CC1", "name": "Comercial"}, 201)
    pr = api.ok("post", "/projects", {"code": "P1", "name": "Expansão"}, 201)
    assert cc["code"] == "CC1" and pr["code"] == "P1"
    assert any(x["id"] == cc["id"] for x in api.ok("get", "/cost-centers"))
    assert any(x["id"] == pr["id"] for x in api.ok("get", "/projects"))


def test_document_carries_dimensions(api, base):
    cc = api.ok("post", "/cost-centers", {"code": "CC1", "name": "Comercial"}, 201)
    pr = api.ok("post", "/projects", {"code": "P1", "name": "Expansão"}, 201)
    doc = invoice(api, base, cc["id"], pr["id"])
    assert doc["cost_center_id"] == cc["id"] and doc["cost_center_code"] == "CC1"
    assert doc["project_id"] == pr["id"] and doc["project_code"] == "P1"


def test_inactive_cost_center_rejected(api, base):
    cc = api.ok("post", "/cost-centers", {"code": "CC1", "name": "x", "status": "inactive"}, 201)
    r = api.post("/sales/documents", {"doc_type": "FT", "series_id": base["ft"], "customer_id": base["customer"]["id"],
                 "cost_center_id": cc["id"], "lines": [{"item_id": base["goods"]["id"], "quantity": "1"}]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "sales.cost_center_inactive"


def test_report_grouped_by_cost_center_and_project(api, base):
    cc = api.ok("post", "/cost-centers", {"code": "CC1", "name": "Comercial"}, 201)
    pr = api.ok("post", "/projects", {"code": "P1", "name": "Expansão"}, 201)
    api.ok("post", f"/sales/documents/{invoice(api, base, cc['id'], pr['id'])['id']}/issue")
    api.ok("post", f"/sales/documents/{invoice(api, base)['id']}/issue")  # sem dimensões

    rep = api.ok("get", f"/sales/reports/summary?date_from={YEAR}-01-01&date_to={YEAR}-12-31&group_by=cost_center")
    rows = {r["key"]: r for r in rep["rows"]}
    assert D(rows[cc["id"]]["base"]) == D("1000.00") and rows[cc["id"]]["label"] == "Comercial"
    assert D(rows["-"]["base"]) == D("1000.00") and rows["-"]["label"] == "Sem centro de custo"

    rep = api.ok("get", f"/sales/reports/summary?date_from={YEAR}-01-01&date_to={YEAR}-12-31&group_by=project")
    rows = {r["key"]: r for r in rep["rows"]}
    assert D(rows[pr["id"]]["base"]) == D("1000.00") and rows[pr["id"]]["label"] == "Expansão"
    assert rows["-"]["label"] == "Sem projecto"


def test_cost_center_propagates_to_ledger(api, base, session_factory):
    cc = api.ok("post", "/cost-centers", {"code": "CC1", "name": "Comercial"}, 201)
    doc = invoice(api, base, cc["id"])
    api.ok("post", f"/sales/documents/{doc['id']}/issue")
    assert api.ok("post", "/accounting/sync")["posted"] == 1

    with session_factory() as db:
        cc_lines = db.scalars(select(JournalEntryLine).where(JournalEntryLine.cost_center == "CC1")).all()
        assert cc_lines, "o lançamento da factura devia levar o centro de custo"
