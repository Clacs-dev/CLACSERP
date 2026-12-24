"""Custeio FIFO e localizações dentro do armazém."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models import CostLayer, LocationBalance, StockBalance
from tests.conftest import PASSWORD, login
from tests.test_inventory import YEAR, Api, _balance, api, receive, setup  # noqa: F401

D = Decimal


def refused(r, status, code):
    assert r.status_code == status and r.json()["error"]["code"] == code, r.text


@pytest.fixture(autouse=True)
def consistent(session_factory):
    """Em todos os testes: as camadas somam o saldo e o seu valor; as localizações nunca passam do saldo."""
    yield
    with session_factory() as db:
        for b in db.scalars(select(StockBalance)):
            layers = db.scalars(select(CostLayer).where(CostLayer.warehouse_id == b.warehouse_id, CostLayer.item_id == b.item_id)).all()
            if layers:
                assert sum(x.quantity for x in layers) == b.quantity and all(x.quantity > 0 for x in layers)
                assert abs(sum(x.quantity * x.unit_cost for x in layers) - b.quantity * b.avg_cost) < D("0.01")
            placed = db.scalars(select(LocationBalance).where(
                LocationBalance.warehouse_id == b.warehouse_id, LocationBalance.item_id == b.item_id)).all()
            assert all(p.quantity >= 0 for p in placed) and sum((p.quantity for p in placed), D(0)) <= b.quantity


def fifo(api):  # noqa: F811
    r = api.c.put("/api/v1/inventory/valuation", json={"method": "fifo", "reason": "Política da empresa"}, headers=api.h)
    assert r.status_code == 200, r.text
    return r.json()


def out(api, setup, qty, **extra):  # noqa: F811
    mov = api.ok("post", "/inventory/movements", {"movement_type": "out", "warehouse_id": setup["principal"],
                 "lines": [{"item_id": setup["goods"]["id"], "quantity": qty, **extra}]}, 201)
    return api.post(f"/inventory/movements/{mov['id']}/confirm")


def layers(api, setup):  # noqa: F811
    return [(D(x["quantity"]), D(x["unit_cost"])) for x in api.ok("get", f"/inventory/valuation/layers?item_id={setup['goods']['id']}")]


# ---------- FIFO ----------
def test_fifo_spends_the_oldest_cost_first(api, setup):  # noqa: F811
    fifo(api)
    receive(api, setup, "10", "600")
    receive(api, setup, "10", "800")
    line = out(api, setup, "15").json()["lines"][0]
    assert D(line["unit_cost"]) == D("666.6667")  # (10×600 + 5×800) / 15
    assert layers(api, setup) == [(5, 800)]
    bal = _balance(api, setup)
    assert (D(bal["quantity"]), D(bal["avg_cost"])) == (5, 800)
    refused(out(api, setup, "6"), 409, "inventory.insufficient_stock")
    assert out(api, setup, "5").status_code == 200 and layers(api, setup) == []


def test_switching_keeps_the_stock_value(api, setup):  # noqa: F811
    receive(api, setup, "10", "600")
    receive(api, setup, "10", "800")
    before = api.ok("get", "/inventory/valuation")
    assert before["method"] == "average" and D(before["total"]) == 14000
    after = fifo(api)
    assert after["method"] == "fifo" and D(after["total"]) == 14000
    assert layers(api, setup) == [(20, 700)]  # o que já existia é a camada mais antiga
    receive(api, setup, "10", "1000")
    assert D(out(api, setup, "25").json()["lines"][0]["unit_cost"]) == 760  # (20×700 + 5×1000) / 25
    r = api.c.put("/api/v1/inventory/valuation", json={"method": "average", "reason": "Voltar"}, headers=api.h)
    assert D(r.json()["total"]) == 5000
    receive(api, setup, "5", "500")
    assert D(_balance(api, setup)["avg_cost"]) == 750
    fifo(api)
    assert layers(api, setup) == [(10, 750)]


def _deliver(api, setup, qty):  # noqa: F811
    doc = api.ok("post", "/sales/documents", {"doc_type": "GR", "series_id": setup["series"]["GR"], "customer_id": setup["customer"]["id"],
                 "lines": [{"item_id": setup["goods"]["id"], "quantity": qty}]}, 201)
    return api.ok("post", f"/sales/documents/{doc['id']}/issue")


def test_cancelled_delivery_returns_to_the_front(api, setup, session_factory):  # noqa: F811
    from app.models import SalesDocumentLine

    fifo(api)
    receive(api, setup, "3", "100")
    receive(api, setup, "10", "200")
    doc = _deliver(api, setup, "4")
    with session_factory() as db:
        cost = db.scalar(select(SalesDocumentLine.cost_amount).where(SalesDocumentLine.document_id == doc["id"]))
    assert cost == 500  # 3×100 + 1×200
    api.ok("post", f"/sales/documents/{doc['id']}/cancel", {"reason": "Engano no cliente"})
    assert layers(api, setup) == [(4, 125), (9, 200)]


def test_transfer_and_count_under_fifo(client, api, setup, org_a):  # noqa: F811
    fifo(api)
    receive(api, setup, "2", "100")
    receive(api, setup, "2", "300")
    shop = api.ok("post", "/inventory/warehouses", {"code": "LOJA", "name": "Loja"}, 201)["id"]
    t = api.ok("post", "/inventory/transfers", {"source_warehouse_id": setup["principal"], "dest_warehouse_id": shop,
               "lines": [{"item_id": setup["goods"]["id"], "quantity": "3"}]}, 201)
    api.ok("post", f"/inventory/transfers/{t['id']}/dispatch")
    api.ok("post", f"/inventory/transfers/{t['id']}/receive")
    totals = {w["warehouse_code"]: D(w["value"]) for w in api.ok("get", "/inventory/valuation")["warehouses"]}
    assert totals == {"PRINCIPAL": 300, "LOJA": 500, "TRANSITO": 0}

    count = api.ok("post", "/inventory/counts", {"warehouse_id": setup["principal"]}, 201)
    api.ok("post", f"/inventory/counts/{count['id']}/record", {"counts": [{"item_id": setup["goods"]["id"], "counted_qty": "4"}]})
    api.ok("post", "/users", {"email": "outro@a.example.com", "full_name": "Outro", "password": PASSWORD, "is_tenant_admin": True}, 201)
    other = Api(client, {**login(client, "outro@a.example.com"), "X-Company-Id": org_a["company_id"]})
    other.ok("post", f"/inventory/counts/{count['id']}/approve")
    assert D(_balance(api, setup)["avg_cost"]) == 300


# ---------- localizações ----------
@pytest.fixture()
def shelves(api, setup):  # noqa: F811
    return {c: api.ok("post", "/inventory/locations", {"warehouse_id": setup["principal"], "code": c}, 201)["id"] for c in ("A1", "B1")}


def where(api, setup):  # noqa: F811
    return {(r["location_code"], r["lot"]): D(r["quantity"]) for r in api.ok("get", f"/inventory/locations/stock?warehouse_id={setup['principal']}")}


def relocate(api, setup, qty, src=None, dst=None, **extra):  # noqa: F811
    return api.post("/inventory/locations/moves", {"moves": [{
        "warehouse_id": setup["principal"], "item_id": setup["goods"]["id"], "from_location_id": src, "to_location_id": dst,
        "quantity": qty, **extra}]})


def test_put_away_and_automatic_picking(api, setup, shelves):  # noqa: F811
    receive(api, setup, "10", "100")
    assert where(api, setup) == {(None, None): 10}
    assert relocate(api, setup, "6", dst=shelves["B1"]).status_code == 200
    assert relocate(api, setup, "2", shelves["B1"], shelves["A1"]).status_code == 200
    assert where(api, setup) == {("A1", None): 2, ("B1", None): 4, (None, None): 4}
    refused(relocate(api, setup, "5", dst=shelves["A1"]), 409, "inventory.location_insufficient")
    refused(relocate(api, setup, "3", shelves["A1"], shelves["B1"]), 409, "inventory.location_insufficient")
    refused(relocate(api, setup, "1", shelves["A1"], shelves["A1"]), 422, "inventory.location_same")

    line = out(api, setup, "3").json()["lines"][0]
    assert [(x["code"], D(x["quantity"])) for x in line["locations"]] == [("A1", 2), ("B1", 1)]
    _deliver(api, setup, "5")
    assert where(api, setup) == {(None, None): 2}
    assert D(_balance(api, setup)["quantity"]) == 2


def test_usual_location_and_chosen_locations(api, setup, shelves):  # noqa: F811
    r = api.c.put("/api/v1/inventory/locations/defaults", headers=api.h, json={
        "warehouse_id": setup["principal"], "item_id": setup["goods"]["id"], "location_id": shelves["B1"]})
    assert r.status_code == 200, r.text
    receive(api, setup, "10", "100")
    assert where(api, setup) == {("B1", None): 10}
    mov = {"movement_type": "in", "warehouse_id": setup["principal"], "lines": [{
        "item_id": setup["goods"]["id"], "quantity": "5", "unit_cost": "100",
        "locations": [{"code": "A1", "quantity": "3"}, {"code": "B1", "quantity": "2"}]}]}
    m = api.ok("post", "/inventory/movements", mov, 201)
    api.ok("post", f"/inventory/movements/{m['id']}/confirm")
    assert where(api, setup) == {("A1", None): 3, ("B1", None): 12}
    refused(out(api, setup, "4", locations=[{"code": "A1", "quantity": "4"}]), 409, "inventory.location_insufficient")
    assert D(_balance(api, setup)["quantity"]) == 15  # a saída recusada não mexeu em nada
    out(api, setup, "1", locations=[{"code": "A1", "quantity": "1"}])
    out(api, setup, "1")  # sem indicação, sai da habitual
    assert where(api, setup) == {("A1", None): 2, ("B1", None): 11}
    mov["lines"][0]["locations"] = [{"code": "A1", "quantity": "1"}]
    refused(api.post("/inventory/movements", mov), 422, "inventory.location_quantity")
    mov["lines"][0]["locations"] = [{"code": "Z9", "quantity": "5"}]
    refused(api.post("/inventory/movements", mov), 422, "inventory.location_not_found")


def test_locations_follow_the_lots(api, setup, shelves):  # noqa: F811
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    milk = api.ok("post", "/items", {"code": "LEITE", "description": "Leite", "unit_id": units["UN"], "tax_code_id": taxes["IVA14"],
                                     "tracking": "lot", "expiry_control": True}, 201)
    setup = {**setup, "goods": milk}
    mov = api.ok("post", "/inventory/movements", {"movement_type": "in", "warehouse_id": setup["principal"], "lines": [{
        "item_id": milk["id"], "quantity": "10", "unit_cost": "1", "lots": [
            {"code": "L1", "quantity": "4", "expiry_date": f"{YEAR + 1}-01-01"}, {"code": "L2", "quantity": "6", "expiry_date": f"{YEAR + 2}-01-01"}]}]}, 201)
    api.ok("post", f"/inventory/movements/{mov['id']}/confirm")
    refused(relocate(api, setup, "4", dst=shelves["A1"]), 422, "inventory.lots_required")
    refused(relocate(api, setup, "5", dst=shelves["A1"], lot="L1"), 409, "inventory.location_insufficient")
    relocate(api, setup, "4", dst=shelves["B1"], lot="L1")
    relocate(api, setup, "6", dst=shelves["A1"], lot="L2")
    assert where(api, setup) == {("A1", "L2"): 6, ("B1", "L1"): 4}
    out(api, setup, "5")  # o lote que expira antes manda, não a ordem das localizações
    assert where(api, setup) == {("A1", "L2"): 5}


def test_location_rules_and_isolation(client, api, setup, shelves, org_b):  # noqa: F811
    body = {"warehouse_id": setup["principal"], "code": "A1"}
    refused(api.post("/inventory/locations", body), 409, "inventory.location_exists")
    refused(api.post("/inventory/locations", {**body, "warehouse_id": setup["wh"]["TRANSITO"]["id"]}), 422, "inventory.warehouse_transit")
    receive(api, setup, "1", "1")
    relocate(api, setup, "1", dst=shelves["A1"])
    url = f"/api/v1/inventory/locations/{shelves['A1']}"
    refused(api.c.patch(url, json={**body, "status": "inactive"}, headers=api.h), 409, "inventory.location_in_use")
    relocate(api, setup, "1", src=shelves["A1"])
    assert api.c.patch(url, json={**body, "status": "inactive"}, headers=api.h).json()["status"] == "inactive"
    refused(relocate(api, setup, "1", dst=shelves["A1"]), 422, "inventory.location_inactive")
    other = Api(client, {**login(client, org_b["admin_email"]), "X-Company-Id": org_b["company_id"]})
    assert other.c.patch(url, json=body, headers=other.h).status_code == 404 and other.ok("get", "/inventory/locations") == []


def test_only_the_company_admin_changes_the_method(client, api, setup):  # noqa: F811
    role = next(r["id"] for r in api.ok("get", "/roles") if r["code"] == "warehouse")
    user = api.ok("post", "/users", {"email": "arm@example.com", "full_name": "Arm", "password": PASSWORD}, 201)
    api.ok("post", f"/users/{user['id']}/assignments", {"company_id": api.h["X-Company-Id"], "role_id": role}, 201)
    h = {**login(client, "arm@example.com"), "X-Company-Id": api.h["X-Company-Id"]}
    assert client.put("/api/v1/inventory/valuation", json={"method": "fifo", "reason": "Teste"}, headers=h).status_code == 403
    assert client.get("/api/v1/inventory/valuation", headers=h).status_code == 200
