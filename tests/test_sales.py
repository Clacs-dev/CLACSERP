from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.clock import today
from app.models import DomainEvent
from tests.conftest import PASSWORD, login

YEAR = today().year
D = Decimal


class Api:
    def __init__(self, client, headers):
        self.c = client
        self.h = headers

    def get(self, url, _json=None, **kw):
        return self.c.get(f"/api/v1{url}", headers=self.h, **kw)

    def post(self, url, json=None, **kw):
        return self.c.post(f"/api/v1{url}", json=json, headers=self.h, **kw)

    def put(self, url, json=None):
        return self.c.put(f"/api/v1{url}", json=json, headers=self.h)

    def patch(self, url, json=None):
        return self.c.patch(f"/api/v1{url}", json=json, headers=self.h)

    def ok(self, method, url, json=None, code=None):
        r = getattr(self, method)(url, json)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


@pytest.fixture()
def setup(api):
    """Artigos, cliente e séries de base."""
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    goods = api.ok("post", "/items", {"code": "A001", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"})
    service = api.ok("post", "/items", {"code": "S001", "description": "Montagem", "item_type": "service",
                                        "unit_id": units["H"], "tax_code_id": taxes["ISE"], "sale_price": "500"})
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um, Lda", "nif": "5417000000",
                                             "address": "Rua 1", "city": "Luanda", "payment_terms_days": 30})
    series = {
        t: api.ok("post", "/series", {"doc_type": t, "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
        for t in ("PP", "ECL", "GR", "FT", "FR", "NC", "ND")
    }
    return {"taxes": taxes, "units": units, "goods": goods, "service": service, "customer": customer, "series": series}


def draft(api, setup, doc_type="FT", lines=None, **extra):
    body = {
        "doc_type": doc_type,
        "series_id": setup["series"][doc_type],
        "customer_id": setup["customer"]["id"],
        "lines": lines or [{"item_id": setup["goods"]["id"], "quantity": "5"}],
        **extra,
    }
    return api.ok("post", "/sales/documents", body, 201)


def receive_stock(api, setup, quantity="100", unit_cost="600", item_id=None):
    """Dá entrada de stock no armazém por defeito (preciso para expedir guias — Fase 2)."""
    wh = next(w for w in api.ok("get", "/inventory/warehouses") if w["is_default"])
    mov = api.ok("post", "/inventory/movements", {
        "movement_type": "in", "warehouse_id": wh["id"],
        "lines": [{"item_id": item_id or setup["goods"]["id"], "quantity": quantity, "unit_cost": unit_cost}],
    }, 201)
    api.ok("post", f"/inventory/movements/{mov['id']}/confirm")


# ---------------------------------------------------------------------------
# Cadastros
# ---------------------------------------------------------------------------
def test_company_defaults_and_item_rules(api, setup):
    assert set(setup["taxes"]) == {"IVA14", "IVA7", "IVA5", "ISE"}
    assert {"UN", "KG", "H"} <= set(setup["units"])
    dup = api.post("/items", {"code": "A001", "description": "x", "unit_id": setup["units"]["UN"],
                              "tax_code_id": setup["taxes"]["IVA14"]})
    assert dup.status_code == 409
    bad_tax = api.post("/tax-codes", {"code": "ZERO", "name": "Zero", "rate": "0"})
    assert bad_tax.status_code == 422
    found = api.ok("get", "/items?q=cadei")
    assert found["total"] == 1 and found["items"][0]["tax_rate"] == "14.0000"


def test_customer_contacts_replace(api, setup):
    cid = setup["customer"]["id"]
    c = api.ok("patch", f"/customers/{cid}", {"contacts": [{"name": "Ana", "email": "ana@example.com"}]})
    assert [x["name"] for x in c["contacts"]] == ["Ana"]
    c = api.ok("patch", f"/customers/{cid}", {"contacts": [{"name": "Rui"}], "phone": "923000000"})
    assert [x["name"] for x in c["contacts"]] == ["Rui"] and c["phone"] == "923000000"


def test_masterdata_isolation(client, api, setup, org_b):
    other = {**login(client, org_b["admin_email"]), "X-Company-Id": org_b["company_id"]}
    assert client.get(f"/api/v1/items/{setup['goods']['id']}", headers=other).status_code == 404
    assert client.get(f"/api/v1/customers/{setup['customer']['id']}", headers=other).status_code == 404


# ---------------------------------------------------------------------------
# Facturação
# ---------------------------------------------------------------------------
def test_invoice_totals_issue_and_immutability(api, setup, session_factory):
    doc = draft(api, setup, lines=[
        {"item_id": setup["goods"]["id"], "quantity": "3", "discount_pct": "10"},
        {"item_id": setup["service"]["id"], "quantity": "1"},
    ])
    assert doc["status"] == "draft" and doc["doc_number"] is None
    assert (D(doc["gross_total"]), D(doc["discount_total"]), D(doc["tax_base"]), D(doc["tax_total"]), D(doc["total"])) == (
        D("3500"), D("300"), D("3200"), D("378"), D("3578"))
    assert {t["tax_code"]: D(t["base"]) for t in doc["tax_summary"]} == {"IVA14": D("2700"), "ISE": D("500")}
    assert doc["lines"][1]["exemption_code"] == "M00"

    issued = api.ok("post", f"/sales/documents/{doc['id']}/issue")
    assert issued["status"] == "issued"
    assert issued["doc_number"] == f"FT A{YEAR}/1"
    assert issued["due_date"] == (today() + timedelta(days=30)).isoformat()

    again = api.ok("post", f"/sales/documents/{doc['id']}/issue")
    assert again["doc_number"] == issued["doc_number"]

    assert api.put(f"/sales/documents/{doc['id']}", {"doc_type": "FT", "series_id": setup["series"]["FT"],
                   "customer_id": setup["customer"]["id"], "lines": [{"item_id": setup["goods"]["id"], "quantity": "1"}]}
                   ).status_code == 409
    assert api.post(f"/sales/documents/{doc['id']}/cancel", {"reason": "erro"}).status_code == 409

    # Mudar o cliente depois não altera o documento emitido.
    api.ok("patch", f"/customers/{setup['customer']['id']}", {"name": "Outro nome"})
    assert api.ok("get", f"/sales/documents/{doc['id']}")["customer_name"] == "Cliente Um, Lda"

    with session_factory() as db:
        ev = db.scalars(select(DomainEvent).where(DomainEvent.aggregate_id == doc["id"])).all()
        assert [e.event_type for e in ev] == ["SalesInvoiceIssued"]


def test_concurrent_issue_allocates_one_number(api, setup):
    doc = draft(api, setup)
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: api.post(f"/sales/documents/{doc['id']}/issue"), range(5)))
    assert [r.status_code for r in results] == [200] * 5
    numbers = {r.json()["doc_number"] for r in results}
    assert numbers == {f"FT A{YEAR}/1"}
    nxt = draft(api, setup)
    assert api.ok("post", f"/sales/documents/{nxt['id']}/issue")["doc_number"] == f"FT A{YEAR}/2"


def test_date_rules(api, setup):
    future = draft(api, setup, issue_date=(today() + timedelta(days=1)).isoformat())
    r = api.post(f"/sales/documents/{future['id']}/issue")
    assert r.status_code == 422 and r.json()["error"]["code"] == "sales.future_date"

    api.ok("post", f"/sales/documents/{draft(api, setup)['id']}/issue")
    if today().timetuple().tm_yday > 1:
        earlier = draft(api, setup, issue_date=(today() - timedelta(days=1)).isoformat())
        r = api.post(f"/sales/documents/{earlier['id']}/issue")
        assert r.status_code == 422 and r.json()["error"]["code"] == "sales.date_order"


def test_price_list_used_when_price_omitted(api, setup):
    pl = api.ok("post", "/price-lists", {"code": "REV", "name": "Revenda",
                                        "prices": [{"item_id": setup["goods"]["id"], "price": "800", "discount_pct": "5"}]})
    api.ok("patch", f"/customers/{setup['customer']['id']}", {"price_list_id": pl["id"]})
    doc = draft(api, setup)
    assert D(doc["lines"][0]["unit_price"]) == D(800) and D(doc["lines"][0]["discount_pct"]) == D(5)
    # Preço explícito prevalece.
    doc = draft(api, setup, lines=[{"item_id": setup["goods"]["id"], "quantity": "1", "unit_price": "950"}])
    assert D(doc["lines"][0]["unit_price"]) == D(950)


def test_quantity_decimals_follow_unit(api, setup):
    r = api.post("/sales/documents", {"doc_type": "FT", "series_id": setup["series"]["FT"],
                                      "customer_id": setup["customer"]["id"],
                                      "lines": [{"item_id": setup["goods"]["id"], "quantity": "1.5"}]})
    assert r.status_code == 422 and r.json()["error"]["field"] == "lines.0.quantity"


# ---------------------------------------------------------------------------
# Ciclo de venda: proposta → encomenda → guia parcial → facturas → nota de crédito
# ---------------------------------------------------------------------------
def test_full_sales_cycle(api, setup):
    s = setup["series"]
    receive_stock(api, setup)  # há stock para a guia expedir
    pp = draft(api, setup, "PP", lines=[{"item_id": setup["goods"]["id"], "quantity": "10"}])
    api.ok("post", f"/sales/documents/{pp['id']}/issue")
    api.ok("post", f"/sales/documents/{pp['id']}/decision", {"decision": "accepted"})

    ecl = api.ok("post", f"/sales/documents/{pp['id']}/convert", {"target_type": "ECL", "series_id": s["ECL"]}, 201)
    ecl = api.ok("post", f"/sales/documents/{ecl['id']}/issue")
    assert ecl["status"] == "approved"
    assert api.ok("get", f"/sales/documents/{pp['id']}")["status"] == "converted"
    ecl_line = ecl["lines"][0]["id"]

    gr = api.ok("post", f"/sales/documents/{ecl['id']}/convert",
                {"target_type": "GR", "series_id": s["GR"], "lines": [{"source_line_id": ecl_line, "quantity": "4"}]}, 201)
    gr = api.ok("post", f"/sales/documents/{gr['id']}/issue")
    ecl = api.ok("get", f"/sales/documents/{ecl['id']}")
    assert ecl["status"] == "partially_fulfilled" and D(ecl["lines"][0]["qty_delivered"]) == 4

    ft1 = api.ok("post", f"/sales/documents/{gr['id']}/convert", {"target_type": "FT", "series_id": s["FT"]}, 201)
    ft1 = api.ok("post", f"/sales/documents/{ft1['id']}/issue")
    assert D(api.ok("get", f"/sales/documents/{ecl['id']}")["lines"][0]["qty_invoiced"]) == 4

    # Factura do restante directamente da encomenda: só 6 pendentes.
    too_much = api.ok("post", f"/sales/documents/{ecl['id']}/convert",
                      {"target_type": "FT", "series_id": s["FT"], "lines": [{"source_line_id": ecl_line, "quantity": "7"}]}, 201)
    r = api.post(f"/sales/documents/{too_much['id']}/issue")
    assert r.status_code == 409 and r.json()["error"]["code"] == "sales.quantity_exceeded"
    api.c.delete(f"/api/v1/sales/documents/{too_much['id']}", headers=api.h)

    ft2 = api.ok("post", f"/sales/documents/{ecl['id']}/convert", {"target_type": "FT", "series_id": s["FT"]}, 201)
    assert D(ft2["lines"][0]["quantity"]) == 6
    api.ok("post", f"/sales/documents/{ft2['id']}/issue")
    assert api.ok("get", f"/sales/documents/{ecl['id']}")["status"] == "fulfilled"
    assert api.post(f"/sales/documents/{ecl['id']}/convert", {"target_type": "FT", "series_id": s["FT"]}).status_code == 409

    # Nota de crédito parcial da primeira factura.
    nc = api.ok("post", f"/sales/documents/{ft1['id']}/convert",
                {"target_type": "NC", "series_id": s["NC"],
                 "lines": [{"source_line_id": ft1["lines"][0]["id"], "quantity": "1"}]}, 201)
    r = api.post(f"/sales/documents/{nc['id']}/issue")
    assert r.status_code == 422 and r.json()["error"]["code"] == "sales.reason_required"
    body = {"doc_type": "NC", "series_id": s["NC"], "customer_id": setup["customer"]["id"], "reason": "Artigo danificado",
            "lines": [{"item_id": setup["goods"]["id"], "quantity": "1", "unit_price": "1",
                       "source_line_id": ft1["lines"][0]["id"]}]}
    nc = api.ok("put", f"/sales/documents/{nc['id']}", body)
    assert D(nc["lines"][0]["unit_price"]) == D(1000)  # preço da factura, não o enviado
    nc = api.ok("post", f"/sales/documents/{nc['id']}/issue")
    assert nc["doc_number"] == f"NC A{YEAR}/1"

    # NC directa (sem factura) é recusada.
    r = api.post("/sales/documents", {**body, "lines": [{"item_id": setup["goods"]["id"], "quantity": "1"}]})
    assert r.status_code == 422

    # Relatório: 10 facturadas - 1 creditada, a 1000 + IVA 14%.
    rep = api.ok("get", f"/sales/reports/summary?date_from={YEAR}-01-01&date_to={YEAR}-12-31&group_by=item")
    assert rep["totals"]["base"] == "9000.00" and rep["totals"]["total"] == "10260.00"
    assert D(rep["rows"][0]["quantity"]) == 9
    by_type = api.ok("get", f"/sales/reports/summary?date_from={YEAR}-01-01&date_to={YEAR}-12-31&group_by=doc_type")
    assert {r["key"]: r["base"] for r in by_type["rows"]} == {"FT": "10000.00", "NC": "-1000.00"}


def test_cancel_delivery_returns_quantity(api, setup):
    s = setup["series"]
    receive_stock(api, setup)
    ecl = api.ok("post", f"/sales/documents/{draft(api, setup, 'ECL')['id']}/issue")
    gr = api.ok("post", f"/sales/documents/{ecl['id']}/convert", {"target_type": "GR", "series_id": s["GR"]}, 201)
    api.ok("post", f"/sales/documents/{gr['id']}/issue")
    assert api.ok("get", f"/sales/documents/{ecl['id']}")["status"] == "fulfilled"
    api.ok("post", f"/sales/documents/{gr['id']}/cancel", {"reason": "Entrega não realizada"})
    ecl = api.ok("get", f"/sales/documents/{ecl['id']}")
    assert ecl["status"] == "approved" and D(ecl["lines"][0]["qty_delivered"]) == 0
    assert api.post(f"/sales/documents/{ecl['id']}/cancel", {"reason": "Cliente desistiu"}).status_code == 200


# ---------------------------------------------------------------------------
# Aprovação de descontos e segregação de funções
# ---------------------------------------------------------------------------
def test_discount_above_limit_needs_approval(client, api, setup, org_a):
    roles = {r["code"]: r["id"] for r in api.ok("get", "/roles")}
    ids = {}
    for email, role in (("vendedor@example.com", "sales"), ("director@example.com", "sales_manager")):
        uid = api.ok("post", "/users", {"email": email, "full_name": email.split("@")[0], "password": PASSWORD}, 201)["id"]
        api.ok("post", f"/users/{uid}/assignments", {"company_id": org_a["company_id"], "role_id": roles[role]}, 201)
        ids[role] = uid
    seller = Api(client, {**login(client, "vendedor@example.com"), "X-Company-Id": org_a["company_id"]})
    manager = Api(client, {**login(client, "director@example.com"), "X-Company-Id": org_a["company_id"]})

    doc = draft(seller, setup, lines=[{"item_id": setup["goods"]["id"], "quantity": "1", "discount_pct": "25"}])
    pending = seller.ok("post", f"/sales/documents/{doc['id']}/issue")
    assert pending["status"] == "pending_approval" and pending["doc_number"] is None
    assert seller.post(f"/sales/documents/{doc['id']}/approve").status_code == 403

    approved = manager.ok("post", f"/sales/documents/{doc['id']}/approve")
    assert approved["status"] == "issued" and approved["approved_by"] == ids["sales_manager"]
    assert approved["doc_number"] == f"FT A{YEAR}/1"

    # Dentro do limite (10%) emite logo; o comercial não pode anular encomendas.
    ok = draft(seller, setup, lines=[{"item_id": setup["goods"]["id"], "quantity": "1", "discount_pct": "10"}])
    assert seller.ok("post", f"/sales/documents/{ok['id']}/issue")["status"] == "issued"
    ecl = seller.ok("post", f"/sales/documents/{draft(seller, setup, 'ECL')['id']}/issue")
    assert seller.post(f"/sales/documents/{ecl['id']}/cancel", {"reason": "teste"}).status_code == 403


def test_credit_limit_blocks_issue(api, setup):
    api.ok("patch", f"/customers/{setup['customer']['id']}", {"credit_limit": "1000"})
    doc = draft(api, setup, lines=[{"item_id": setup["goods"]["id"], "quantity": "5", "unit_price": "1000"}])
    r = api.post(f"/sales/documents/{doc['id']}/issue")
    assert r.status_code == 409 and r.json()["error"]["code"] == "sales.credit_limit"
