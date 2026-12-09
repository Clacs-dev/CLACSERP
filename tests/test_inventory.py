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
        r = getattr(self, method)(url, json) if method != "get" else self.get(url)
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
    service = api.ok("post", "/items", {"code": "S001", "description": "Montagem", "item_type": "service",
                                        "unit_id": units["H"], "tax_code_id": taxes["ISE"], "sale_price": "500"}, 201)
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um, Lda", "nif": "5417000000",
                                             "address": "Rua 1", "city": "Luanda", "payment_terms_days": 30}, 201)
    series = {t: api.ok("post", "/series", {"doc_type": t, "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
              for t in ("ECL", "GR")}
    wh = {w["code"]: w for w in api.ok("get", "/inventory/warehouses")}
    return {"goods": goods, "service": service, "customer": customer, "series": series, "wh": wh,
            "principal": wh["PRINCIPAL"]["id"]}


def _balance(api, setup, warehouse_id=None, item_id=None):
    wid = warehouse_id or setup["principal"]
    iid = item_id or setup["goods"]["id"]
    rows = api.ok("get", f"/inventory/stock?warehouse_id={wid}&item_id={iid}")
    return rows[0] if rows else None


def receive(api, setup, qty, cost, warehouse_id=None, item_id=None):
    mov = api.ok("post", "/inventory/movements", {
        "movement_type": "in", "warehouse_id": warehouse_id or setup["principal"],
        "lines": [{"item_id": item_id or setup["goods"]["id"], "quantity": qty, "unit_cost": cost}],
    }, 201)
    return api.ok("post", f"/inventory/movements/{mov['id']}/confirm")


# ---------------------------------------------------------------------------
# Armazéns
# ---------------------------------------------------------------------------
def test_default_warehouses_and_crud(api, setup):
    assert setup["wh"]["PRINCIPAL"]["is_default"] is True
    assert setup["wh"]["TRANSITO"]["is_transit"] is True
    api.ok("post", "/inventory/warehouses", {"code": "LOJA", "name": "Loja"}, 201)
    assert api.post("/inventory/warehouses", {"code": "LOJA", "name": "x"}).status_code == 409


# ---------------------------------------------------------------------------
# Movimentos e valorização (custo médio ponderado)
# ---------------------------------------------------------------------------
def test_weighted_average_cost(api, setup):
    receive(api, setup, "10", "600")       # 10 @ 600
    receive(api, setup, "10", "800")       # +10 @ 800 -> média 700
    bal = _balance(api, setup)
    assert D(bal["quantity"]) == 20 and D(bal["avg_cost"]) == D("700")
    assert D(bal["available"]) == 20

    # saída de 5: quantidade baixa, custo médio mantém-se
    mov = api.ok("post", "/inventory/movements", {"movement_type": "out", "warehouse_id": setup["principal"],
                 "lines": [{"item_id": setup["goods"]["id"], "quantity": "5"}]}, 201)
    out = api.ok("post", f"/inventory/movements/{mov['id']}/confirm")
    assert out["lines"][0]["unit_cost"] == "700.0000"   # saída valorizada ao custo médio
    bal = _balance(api, setup)
    assert D(bal["quantity"]) == 15 and D(bal["avg_cost"]) == D("700")


def test_out_blocks_negative_stock(api, setup):
    receive(api, setup, "3", "600")
    mov = api.ok("post", "/inventory/movements", {"movement_type": "out", "warehouse_id": setup["principal"],
                 "lines": [{"item_id": setup["goods"]["id"], "quantity": "5"}]}, 201)
    r = api.post(f"/inventory/movements/{mov['id']}/confirm")
    assert r.status_code == 409 and r.json()["error"]["code"] == "inventory.insufficient_stock"


def test_service_item_has_no_stock(api, setup):
    r = api.post("/inventory/movements", {"movement_type": "in", "warehouse_id": setup["principal"],
                 "lines": [{"item_id": setup["service"]["id"], "quantity": "1", "unit_cost": "10"}]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "inventory.item_not_stockable"


def test_kardex_lists_movements(api, setup):
    receive(api, setup, "10", "600")
    receive(api, setup, "4", "600")
    k = api.ok("get", f"/inventory/stock/kardex?item_id={setup['goods']['id']}")
    assert len(k) == 2 and all(row["direction"] == 1 for row in k)


# ---------------------------------------------------------------------------
# Integração com Vendas
# ---------------------------------------------------------------------------
def _issue_ecl(api, setup, qty):
    doc = api.ok("post", "/sales/documents", {"doc_type": "ECL", "series_id": setup["series"]["ECL"],
                 "customer_id": setup["customer"]["id"],
                 "lines": [{"item_id": setup["goods"]["id"], "quantity": qty}]}, 201)
    return api.ok("post", f"/sales/documents/{doc['id']}/issue")


def test_order_reserves_and_delivery_issues_stock(api, setup):
    receive(api, setup, "10", "600")
    ecl = _issue_ecl(api, setup, "4")
    bal = _balance(api, setup)
    assert D(bal["reserved"]) == 4 and D(bal["available"]) == 6     # reservado, físico intacto
    assert len(api.ok("get", "/inventory/reservations")) == 1

    gr = api.ok("post", f"/sales/documents/{ecl['id']}/convert",
                {"target_type": "GR", "series_id": setup["series"]["GR"]}, 201)
    api.ok("post", f"/sales/documents/{gr['id']}/issue")
    bal = _balance(api, setup)
    assert D(bal["quantity"]) == 6 and D(bal["reserved"]) == 0      # baixa física e reserva libertada

    # anular a guia repõe o stock
    api.ok("post", f"/sales/documents/{gr['id']}/cancel", {"reason": "Entrega falhada"})
    bal = _balance(api, setup)
    assert D(bal["quantity"]) == 10


def test_delivery_blocked_without_stock(api, setup):
    ecl = _issue_ecl(api, setup, "4")           # sem stock: reserva 0, encomenda emite na mesma
    assert D(_balance(api, setup)["reserved"] if _balance(api, setup) else 0) == 0
    gr = api.ok("post", f"/sales/documents/{ecl['id']}/convert",
                {"target_type": "GR", "series_id": setup["series"]["GR"]}, 201)
    r = api.post(f"/sales/documents/{gr['id']}/issue")
    assert r.status_code == 409 and r.json()["error"]["code"] == "inventory.insufficient_stock"


# ---------------------------------------------------------------------------
# Transferências
# ---------------------------------------------------------------------------
def test_transfer_between_warehouses(api, setup):
    receive(api, setup, "10", "600")
    loja = api.ok("post", "/inventory/warehouses", {"code": "LOJA", "name": "Loja"}, 201)["id"]
    t = api.ok("post", "/inventory/transfers", {"source_warehouse_id": setup["principal"], "dest_warehouse_id": loja,
               "lines": [{"item_id": setup["goods"]["id"], "quantity": "4"}]}, 201)
    api.ok("post", f"/inventory/transfers/{t['id']}/dispatch")
    assert D(_balance(api, setup)["quantity"]) == 6                       # saiu da origem
    assert _balance(api, setup, warehouse_id=loja) is None or D(_balance(api, setup, warehouse_id=loja)["quantity"]) == 0

    api.ok("post", f"/inventory/transfers/{t['id']}/receive")
    assert D(_balance(api, setup)["quantity"]) == 6
    dest = _balance(api, setup, warehouse_id=loja)
    assert D(dest["quantity"]) == 4 and D(dest["avg_cost"]) == D("600")   # custo acompanha a transferência
