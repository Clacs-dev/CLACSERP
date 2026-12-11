"""Retenção na fonte (§4.2) e margem/custo nos relatórios (§4.7)."""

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

    def put(self, url, json=None):
        return self.c.put(f"/api/v1{url}", json=json, headers=self.h)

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
    return {"taxes": taxes, "units": units, "customer": customer}


def series(api, doc_type):
    return api.ok("post", "/series", {"doc_type": doc_type, "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]


def receive_stock(api, item_id, quantity="100", unit_cost="600"):
    wh = next(w for w in api.ok("get", "/inventory/warehouses") if w["is_default"])
    mov = api.ok("post", "/inventory/movements", {"movement_type": "in", "warehouse_id": wh["id"],
                 "lines": [{"item_id": item_id, "quantity": quantity, "unit_cost": unit_cost}]}, 201)
    api.ok("post", f"/inventory/movements/{mov['id']}/confirm")


# ---------------------------------------------------------------------------
# Retenção na fonte
# ---------------------------------------------------------------------------
def test_retention_totals_and_net_receivable(api, base):
    svc = api.ok("post", "/items", {"code": "S1", "description": "Consultoria", "item_type": "service",
                 "unit_id": base["units"]["H"], "tax_code_id": base["taxes"]["ISE"],
                 "sale_price": "1000", "retention_rate": "6.5"}, 201)
    assert D(svc["retention_rate"]) == D("6.5")

    doc = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": series(api, "FT"),
                 "customer_id": base["customer"]["id"], "lines": [{"item_id": svc["id"], "quantity": "1"}]}, 201)
    line = doc["lines"][0]
    assert D(line["retention_rate"]) == D("6.5") and D(line["retention_amount"]) == D("65.00")
    assert (D(doc["total"]), D(doc["retention_total"]), D(doc["net_total"])) == (D("1000.00"), D("65.00"), D("935.00"))

    api.ok("post", f"/sales/documents/{doc['id']}/issue")
    # O documento em aberto (a receber) é o líquido que o cliente efectivamente paga.
    item = api.ok("get", f"/accounts/open-items?kind=receivable&party_id={base['customer']['id']}")["items"][0]
    assert D(item["original_amount"]) == D("935.00")


def test_retention_rate_override_per_line(api, base):
    goods = api.ok("post", "/items", {"code": "A1", "description": "Cadeira", "unit_id": base["units"]["UN"],
                   "tax_code_id": base["taxes"]["IVA14"], "sale_price": "1000"}, 201)  # artigo sem retenção
    doc = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": series(api, "FT"),
                 "customer_id": base["customer"]["id"],
                 "lines": [{"item_id": goods["id"], "quantity": "1", "retention_rate": "5"}]}, 201)
    assert D(doc["lines"][0]["retention_amount"]) == D("50.00")  # 5% de 1000
    # Total 1140 (c/ IVA 14%); líquido = 1140 - 50.
    assert (D(doc["total"]), D(doc["retention_total"]), D(doc["net_total"])) == (D("1140.00"), D("50.00"), D("1090.00"))


def test_retention_in_ledger_balances(api, base):
    goods = api.ok("post", "/items", {"code": "A1", "description": "Cadeira", "unit_id": base["units"]["UN"],
                   "tax_code_id": base["taxes"]["IVA14"], "sale_price": "1000", "retention_rate": "6.5"}, 201)
    accounts = {a["code"]: a["id"] for a in api.ok("get", "/accounting/accounts")}
    mapping = api.ok("get", "/accounting/mapping")
    mapping["retention_receivable_account_id"] = accounts["3432"]
    api.ok("put", "/accounting/mapping", mapping)

    doc = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": series(api, "FT"),
                 "customer_id": base["customer"]["id"],
                 "lines": [{"item_id": goods["id"], "quantity": "1", "unit_price": "1000"}]}, 201)
    api.ok("post", f"/sales/documents/{doc['id']}/issue")
    assert api.ok("post", "/accounting/sync")["posted"] == 1

    tb = {r["account_code"]: r for r in api.ok("get", "/accounting/trial-balance")}
    # Dr clientes 1075 + Dr retenção 65 = Cr vendas 1000 + Cr IVA 140 (equilibrado).
    assert D(tb["31"]["debit"]) == D("1075") and D(tb["3432"]["debit"]) == D("65")
    assert D(tb["71"]["credit"]) == D("1000") and D(tb["3431"]["credit"]) == D("140")


# ---------------------------------------------------------------------------
# Margem / custo
# ---------------------------------------------------------------------------
def test_margin_estimated_from_avg_cost_direct_invoice(api, base):
    goods = api.ok("post", "/items", {"code": "A1", "description": "Cadeira", "unit_id": base["units"]["UN"],
                   "tax_code_id": base["taxes"]["IVA14"], "sale_price": "1000"}, 201)
    receive_stock(api, goods["id"], "100", "600")  # custo médio 600

    doc = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": series(api, "FT"),
                 "customer_id": base["customer"]["id"], "lines": [{"item_id": goods["id"], "quantity": "5"}]}, 201)
    issued = api.ok("post", f"/sales/documents/{doc['id']}/issue")
    assert D(issued["lines"][0]["cost_amount"]) == D("3000.00")  # 5 x 600 (estimado pelo CMP)

    rep = api.ok("get", f"/sales/reports/summary?date_from={YEAR}-01-01&date_to={YEAR}-12-31&group_by=item")
    row = rep["rows"][0]
    assert (D(row["base"]), D(row["cost"]), D(row["margin"])) == (D("5000.00"), D("3000.00"), D("2000.00"))
    assert D(rep["totals"]["margin"]) == D("2000.00")


def test_margin_cost_carried_through_guide(api, base):
    goods = api.ok("post", "/items", {"code": "A1", "description": "Cadeira", "unit_id": base["units"]["UN"],
                   "tax_code_id": base["taxes"]["IVA14"], "sale_price": "1000"}, 201)
    receive_stock(api, goods["id"], "100", "600")
    s = {t: series(api, t) for t in ("ECL", "GR", "FT")}

    ecl = api.ok("post", "/sales/documents", {"doc_type": "ECL", "series_id": s["ECL"],
                 "customer_id": base["customer"]["id"], "lines": [{"item_id": goods["id"], "quantity": "4"}]}, 201)
    api.ok("post", f"/sales/documents/{ecl['id']}/issue")
    gr = api.ok("post", f"/sales/documents/{ecl['id']}/convert", {"target_type": "GR", "series_id": s["GR"]}, 201)
    gr = api.ok("post", f"/sales/documents/{gr['id']}/issue")
    assert D(gr["lines"][0]["cost_amount"]) == D("2400.00")  # 4 x 600 dado na baixa de stock

    ft = api.ok("post", f"/sales/documents/{gr['id']}/convert", {"target_type": "FT", "series_id": s["FT"]}, 201)
    ft = api.ok("post", f"/sales/documents/{ft['id']}/issue")
    assert D(ft["lines"][0]["cost_amount"]) == D("2400.00")  # custo herdado da guia

    rep = api.ok("get", f"/sales/reports/summary?date_from={YEAR}-01-01&date_to={YEAR}-12-31&group_by=item")
    row = rep["rows"][0]
    assert (D(row["base"]), D(row["cost"]), D(row["margin"])) == (D("4000.00"), D("2400.00"), D("1600.00"))
