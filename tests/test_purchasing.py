from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.clock import today
from app.models import DomainEvent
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

    def patch(self, url, json=None):
        return self.c.patch(f"/api/v1{url}", json=json, headers=self.h)

    def ok(self, method, url, json=None, code=None):
        r = self.get(url) if method == "get" else getattr(self, method)(url, json)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


@pytest.fixture()
def setup(api):
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    goods = api.ok("post", "/items", {"code": "A001", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"}, 201)
    wh = {w["code"]: w["id"] for w in api.ok("get", "/inventory/warehouses")}
    supplier = api.ok("post", "/purchasing/suppliers",
                      {"code": "F001", "legal_name": "Fornecedor Um, Lda", "nif": "5000000000"}, 201)
    return {"taxes": taxes, "goods": goods, "principal": wh["PRINCIPAL"], "supplier": supplier}


def _stock(api, setup):
    rows = api.ok("get", f"/inventory/stock?warehouse_id={setup['principal']}&item_id={setup['goods']['id']}")
    return rows[0] if rows else None


def _order(api, setup, qty="10", price="600"):
    order = api.ok("post", "/purchasing/orders", {
        "supplier_id": setup["supplier"]["id"], "warehouse_id": setup["principal"],
        "lines": [{"item_id": setup["goods"]["id"], "quantity": qty, "unit_price": price}],
    }, 201)
    return api.ok("post", f"/purchasing/orders/{order['id']}/issue")


# ---------------------------------------------------------------------------
# Fornecedores
# ---------------------------------------------------------------------------
def test_supplier_crud(api, setup):
    assert api.post("/purchasing/suppliers", {"code": "F001", "legal_name": "Outro"}).status_code == 409
    found = api.ok("get", "/purchasing/suppliers?q=fornecedor")
    assert found["total"] == 1
    upd = api.ok("patch", f"/purchasing/suppliers/{setup['supplier']['id']}",
                 {"code": "F001", "legal_name": "Fornecedor Um, Lda", "phone": "923000000"})
    assert upd["phone"] == "923000000"


# ---------------------------------------------------------------------------
# Requisições
# ---------------------------------------------------------------------------
def test_requisition_flow(api, setup):
    req = api.ok("post", "/purchasing/requisitions", {
        "department": "TI", "requester": "Ana", "priority": "high",
        "lines": [{"item_id": setup["goods"]["id"], "quantity": "5", "estimated_price": "600"}],
    }, 201)
    assert req["status"] == "draft"
    api.ok("post", f"/purchasing/requisitions/{req['id']}/submit")
    approved = api.ok("post", f"/purchasing/requisitions/{req['id']}/decision", {"decision": "approved"})
    assert approved["status"] == "approved"


# ---------------------------------------------------------------------------
# Encomenda → recepção → stock
# ---------------------------------------------------------------------------
def test_order_totals_and_issue(api, setup):
    order = api.ok("post", "/purchasing/orders", {
        "supplier_id": setup["supplier"]["id"], "warehouse_id": setup["principal"],
        "lines": [{"item_id": setup["goods"]["id"], "quantity": "10", "unit_price": "600"}],
    }, 201)
    assert order["status"] == "draft" and order["doc_number"] is None
    assert (order["tax_base"], order["tax_total"], order["total"]) == ("6000.00", "840.00", "6840.00")
    issued = api.ok("post", f"/purchasing/orders/{order['id']}/issue")
    assert issued["status"] == "approved" and issued["doc_number"] == f"ECF A{YEAR}/1"


def test_receipt_increases_stock_partial_then_full(api, setup):
    order = _order(api, setup, "10", "600")
    line_id = order["lines"][0]["id"]

    r1 = api.ok("post", f"/purchasing/orders/{order['id']}/receipts",
                {"lines": [{"order_line_id": line_id, "quantity": "4"}]}, 201)
    api.ok("post", f"/purchasing/receipts/{r1['id']}/confirm")
    assert D(_stock(api, setup)["quantity"]) == 4 and D(_stock(api, setup)["avg_cost"]) == 600
    assert api.ok("get", f"/purchasing/orders/{order['id']}")["status"] == "partially_received"

    # recepção do restante (linhas vazias = tudo o que falta)
    r2 = api.ok("post", f"/purchasing/orders/{order['id']}/receipts", {"lines": []}, 201)
    api.ok("post", f"/purchasing/receipts/{r2['id']}/confirm")
    assert D(_stock(api, setup)["quantity"]) == 10
    assert api.ok("get", f"/purchasing/orders/{order['id']}")["status"] == "received"


def test_over_receipt_blocked(api, setup):
    order = _order(api, setup, "10", "600")
    line_id = order["lines"][0]["id"]
    r = api.post(f"/purchasing/orders/{order['id']}/receipts", {"lines": [{"order_line_id": line_id, "quantity": "11"}]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "purchasing.over_receipt"


def test_inactive_supplier_blocks_order(api, setup):
    api.ok("patch", f"/purchasing/suppliers/{setup['supplier']['id']}",
           {"code": "F001", "legal_name": "Fornecedor Um, Lda", "status": "inactive"})
    r = api.post("/purchasing/orders", {"supplier_id": setup["supplier"]["id"], "warehouse_id": setup["principal"],
                 "lines": [{"item_id": setup["goods"]["id"], "quantity": "1", "unit_price": "600"}]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "purchasing.supplier_inactive"


# ---------------------------------------------------------------------------
# Facturas de fornecedor
# ---------------------------------------------------------------------------
def test_invoice_validate_emits_event_and_blocks_duplicate(api, setup, session_factory):
    order = _order(api, setup, "10", "600")
    inv = api.ok("post", "/purchasing/invoices", {
        "supplier_id": setup["supplier"]["id"], "supplier_invoice_number": "FT-2026-001", "order_id": order["id"],
    }, 201)
    assert inv["total"] == "6840.00" and D(inv["lines"][0]["quantity"]) == 10

    # duplicado (mesmo fornecedor + número) é bloqueado
    dup = api.post("/purchasing/invoices", {"supplier_id": setup["supplier"]["id"],
                   "supplier_invoice_number": "FT-2026-001", "order_id": order["id"]})
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "purchasing.duplicate_invoice"

    validated = api.ok("post", f"/purchasing/invoices/{inv['id']}/validate")
    assert validated["status"] == "validated" and validated["doc_number"] == f"VFT A{YEAR}/1"
    assert D(api.ok("get", f"/purchasing/orders/{order['id']}")["lines"][0]["qty_invoiced"]) == 10

    with session_factory() as db:
        ev = db.scalars(select(DomainEvent).where(DomainEvent.aggregate_id == inv["id"])).all()
        assert [e.event_type for e in ev] == ["PurchaseInvoiceValidated"]


def test_partial_invoice_tracks_order_and_blocks_excess(api, setup):
    order = _order(api, setup, "10", "600")

    def invoice(number, qty=None):
        body = {"supplier_id": setup["supplier"]["id"], "supplier_invoice_number": number, "order_id": order["id"]}
        if qty:
            body["lines"] = [{"item_id": setup["goods"]["id"], "quantity": qty, "unit_price": "600"}]
        return api.post("/purchasing/invoices", body)

    first, second = invoice("F-1", "4").json(), invoice("F-2", "7").json()
    api.ok("post", f"/purchasing/invoices/{first['id']}/validate")
    assert D(api.ok("get", f"/purchasing/orders/{order['id']}")["lines"][0]["qty_invoiced"]) == 4

    # a segunda cabia quando foi criada, mas já não cabe ao validar
    r = api.post(f"/purchasing/invoices/{second['id']}/validate")
    assert r.status_code == 409 and r.json()["error"]["code"] == "purchasing.over_invoice"
    r = invoice("F-3", "7")
    assert r.status_code == 409 and r.json()["error"]["code"] == "purchasing.over_invoice"
    # sem linhas, factura só o que falta
    assert D(invoice("F-4").json()["lines"][0]["quantity"]) == 6
