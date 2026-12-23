"""Stock mínimo: aviso, proposta que desconta o que já vem a caminho e requisição automática."""

from decimal import Decimal

import pytest

from app.services import purchasing
from tests.conftest import login
from tests.test_concurrency import interleave
from tests.test_lots import base, day, lot, milk, movement, refused  # noqa: F401 — fixture partilhada
from tests.test_purchasing import Api, api  # noqa: F401 — fixture partilhada

D = Decimal
REQ = "/purchasing/requisitions"


def levels(api, *rows):  # noqa: F811
    return api.c.put("/api/v1/inventory/stock-levels", headers=api.h, json={"levels": [
        {"warehouse_id": w, "item_id": i, "min_quantity": lo, "max_quantity": hi} for w, i, lo, hi in rows]})


def low(api, query=""):  # noqa: F811
    return {(r["warehouse_code"], r["item_code"]): r for r in api.ok("get", f"/inventory/replenishment{query}")}


@pytest.fixture()
def stock(api, base):  # noqa: F811
    """Cadeira: 10 no principal, mínimo 5, repor até 20."""
    assert movement(api, "in", base["main"], base["chair"], "10").status_code == 200
    r = levels(api, (base["main"], base["chair"], "5", "20"))
    assert r.status_code == 200, r.text
    return base


def test_alert_when_available_reaches_the_minimum(api, stock):  # noqa: F811
    main, chair = stock["main"], stock["chair"]
    assert low(api) == {}
    everything = low(api, "?only_low=false")["PRINCIPAL", "CADEIRA"]
    assert (everything["low"], D(everything["suggested_quantity"])) == (False, 0)
    movement(api, "out", main, chair, "3")
    assert low(api) == {}
    # o que está reservado para clientes já não conta: 7 em stock − 2 reservados = 5
    ecl = api.ok("post", "/sales/documents", {"doc_type": "ECL", "customer_id": stock["customer"],
                 "lines": [{"item_id": chair, "quantity": "2"}]}, 201)
    api.ok("post", f"/sales/documents/{ecl['id']}/issue")
    row = low(api)["PRINCIPAL", "CADEIRA"]
    assert (D(row["available"]), D(row["suggested_quantity"]), row["out_of_stock"]) == (5, 15, False)
    assert D(row["estimated_price"]) == 100 and row["last_supplier_id"] is None  # nunca comprado: custo médio
    inv = api.ok("get", "/bi/dashboard")["inventory"]
    assert (inv["low_stock"], inv["out_of_stock"]) == (1, 0)


def test_suggestion_discounts_what_is_already_coming(api, stock):  # noqa: F811
    main, shop, chair = stock["main"], stock["shop"], stock["chair"]
    assert levels(api, (shop, chair, "2", "8")).status_code == 200
    row = low(api)["LOJA", "CADEIRA"]
    assert (row["out_of_stock"], D(row["suggested_quantity"]), D(row["available_elsewhere"])) == (True, 8, 10)

    tr = api.ok("post", "/inventory/transfers", {"source_warehouse_id": main, "dest_warehouse_id": shop,
                "lines": [{"item_id": chair, "quantity": "1"}]}, 201)
    api.ok("post", f"/inventory/transfers/{tr['id']}/dispatch")
    row = low(api)["LOJA", "CADEIRA"]
    assert (D(row["in_transit"]), D(row["suggested_quantity"])) == (1, 7)

    order = api.ok("post", "/purchasing/orders", {"supplier_id": stock["supplier"], "warehouse_id": shop,
                   "lines": [{"item_id": chair, "quantity": "6", "unit_price": "200", "discount_pct": "10"}]}, 201)
    row = low(api)["LOJA", "CADEIRA"]  # continua em falta, mas já não há nada a pedir
    assert (row["low"], D(row["ordered"]), D(row["projected"]), D(row["suggested_quantity"])) == (True, 6, 7, 0)
    api.ok("post", f"/purchasing/orders/{order['id']}/issue")
    receipt = api.ok("post", f"/purchasing/orders/{order['id']}/receipts", {
        "lines": [{"order_line_id": order["lines"][0]["id"], "quantity": "2"}]}, 201)
    api.ok("post", f"/purchasing/receipts/{receipt['id']}/confirm")
    row = low(api)["LOJA", "CADEIRA"]  # recebidos 2, faltam 4: não se contam duas vezes
    assert (D(row["available"]), D(row["ordered"]), D(row["projected"])) == (2, 4, 7)
    assert (row["last_supplier_name"], D(row["estimated_price"])) == ("Fornecedor Um", 180)


def test_requisition_from_replenishment(api, stock):  # noqa: F811
    main, chair = stock["main"], stock["chair"]
    body = {"warehouse_id": main}
    refused(api.post(f"{REQ}/replenishment", body), 409, "inventory.nothing_to_replenish")
    movement(api, "out", main, chair, "6")
    req = api.ok("post", f"{REQ}/replenishment", body, 201)
    assert (req["status"], req["warehouse_id"], req["department"]) == ("draft", main, "Armazém")
    assert [(ln["item_code"], D(ln["quantity"])) for ln in req["lines"]] == [("CADEIRA", 16)]
    assert D(low(api)["PRINCIPAL", "CADEIRA"]["requested"]) == 16
    refused(api.post(f"{REQ}/replenishment", body), 409, "inventory.nothing_to_replenish")  # não pede duas vezes

    # rejeitada volta a propor; aprovada e passada a encomenda, conta uma só vez
    api.ok("post", f"{REQ}/{req['id']}/submit")
    api.ok("post", f"{REQ}/{req['id']}/decision", {"decision": "rejected", "reason": "Sem verba"})
    assert D(low(api)["PRINCIPAL", "CADEIRA"]["suggested_quantity"]) == 16
    req = api.ok("post", f"{REQ}/replenishment", {**body, "item_ids": [chair]}, 201)
    api.ok("post", f"{REQ}/{req['id']}/submit")
    api.ok("post", f"{REQ}/{req['id']}/decision", {"decision": "approved"})
    order = api.ok("post", "/purchasing/orders", {"supplier_id": stock["supplier"], "warehouse_id": main,
                   "requisition_id": req["id"], "lines": [{"item_id": chair, "quantity": "16", "unit_price": "100"}]}, 201)
    row = low(api)["PRINCIPAL", "CADEIRA"]
    assert (D(row["requested"]), D(row["ordered"]), D(row["projected"])) == (0, 16, 20)
    api.ok("post", f"/purchasing/orders/{order['id']}/cancel", {"reason": "Fornecedor sem stock"})
    assert D(low(api)["PRINCIPAL", "CADEIRA"]["suggested_quantity"]) == 16


def test_two_simultaneous_requests_do_not_order_twice(api, stock, monkeypatch):  # noqa: F811
    movement(api, "out", stock["main"], stock["chair"], "8")
    ask = lambda: api.post(f"{REQ}/replenishment", {"warehouse_id": stock["main"]})  # noqa: E731
    other = interleave(monkeypatch, purchasing, "create_requisition", ask)
    first = ask()
    assert (first.status_code, other[0].status_code) == (409, 201), first.text
    assert api.ok("get", REQ)["total"] == 1


def test_expired_lots_do_not_hide_a_shortage(api, base):  # noqa: F811
    milk(api, base, lot("VELHO", "30", day(-1)), lot("BOM", "2", day(60)))
    levels(api, (base["main"], base["milk"], "5", "10.5"))
    row = low(api)["PRINCIPAL", "LEITE"]
    assert D(row["available"]) == 2
    assert D(row["suggested_quantity"]) == 9  # 8,5 arredondado para cima: a unidade não admite decimais


def test_level_rules_permissions_and_isolation(api, stock, client, org_b):  # noqa: F811
    main, chair = stock["main"], stock["chair"]
    refused(levels(api, (main, chair, "5", "5")), 422, "inventory.bad_level")
    refused(levels(api, (main, chair, "1", "5"), (main, chair, "2", "5")), 422, "inventory.level_repeated")
    transit = next(w["id"] for w in api.ok("get", "/inventory/warehouses") if w["is_transit"])
    refused(levels(api, (transit, chair, "1", "5")), 422, "inventory.warehouse_transit")
    assert levels(api, (main, chair, "12", "30")).status_code == 200  # actualiza, não duplica
    rows = api.ok("get", f"/inventory/stock-levels?item_id={chair}")
    assert [(D(r["min_quantity"]), D(r["max_quantity"])) for r in rows] == [(12, 30)]
    assert len(low(api)) == 1

    other = Api(client, {**login(client, org_b["admin_email"]), "X-Company-Id": org_b["company_id"]})
    assert other.ok("get", "/inventory/stock-levels") == [] == other.ok("get", "/inventory/replenishment")
    assert levels(other, (main, chair, "1", "2")).status_code in (404, 422)
    url = f"/api/v1/inventory/stock-levels/{rows[0]['id']}"
    assert client.delete(url, headers=other.h).status_code == 404
    assert client.delete(url, headers=api.h).status_code == 204
    assert low(api, "?only_low=false") == {}
