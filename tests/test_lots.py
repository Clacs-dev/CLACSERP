"""Lotes, números de série e validades: do fornecedor ao cliente, sem perder a correspondência com o stock."""

import io
from datetime import timedelta
from decimal import Decimal

import pytest
from pypdf import PdfReader
from sqlalchemy import select

from app.core.clock import today
from app.models import LotBalance, StockBalance
from app.services import inventory
from tests.conftest import PASSWORD, login
from tests.test_concurrency import interleave
from tests.test_purchasing import Api, api  # noqa: F401 — fixture partilhada

D = Decimal


def day(n):
    return (today() + timedelta(days=n)).isoformat()


def refused(response, status, code):
    assert response.status_code == status and response.json()["error"]["code"] == code, response.text


@pytest.fixture()
def base(api, session_factory):  # noqa: F811
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}

    def item(code, **extra):
        return api.ok("post", "/items", {"code": code, "description": f"Artigo {code}", "unit_id": units["UN"],
                                         "tax_code_id": taxes["IVA14"], "sale_price": "1000", **extra}, 201)["id"]

    wh = {w["code"]: w["id"] for w in api.ok("get", "/inventory/warehouses")}
    wh["LOJA"] = api.ok("post", "/inventory/warehouses", {"code": "LOJA", "name": "Loja"}, 201)["id"]
    yield {
        "milk": item("LEITE", tracking="lot", expiry_control=True), "phone": item("TELEF", tracking="serial"),
        "chair": item("CADEIRA"), "main": wh["PRINCIPAL"], "shop": wh["LOJA"],
        "customer": api.ok("post", "/customers", {"code": "C1", "name": "Cliente Um", "nif": "5417000000"}, 201)["id"],
        "supplier": api.ok("post", "/purchasing/suppliers", {"code": "F1", "legal_name": "Fornecedor Um"}, 201)["id"],
    }
    # Em todos os testes: a soma dos lotes tem de ser igual ao saldo de cada armazém.
    with session_factory() as db:
        lots = {}
        for b in db.scalars(select(LotBalance)):
            assert b.quantity >= 0
            lots[b.warehouse_id, b.item_id] = lots.get((b.warehouse_id, b.item_id), D(0)) + b.quantity
        for b in db.scalars(select(StockBalance)):
            if b.item_id in {k[1] for k in lots}:
                assert lots.get((b.warehouse_id, b.item_id), D(0)) == b.quantity


def movement(api, kind, warehouse, item, qty, lots=(), confirm=True):  # noqa: F811
    r = api.post("/inventory/movements", {"movement_type": kind, "warehouse_id": warehouse, "lines": [
        {"item_id": item, "quantity": qty, "unit_cost": "100", "lots": list(lots)}]})
    return api.post(f"/inventory/movements/{r.json()['id']}/confirm") if confirm and r.status_code == 201 else r


def lot(code, qty="1", expiry=None):
    return {"code": code, "quantity": qty, "expiry_date": expiry}


def milk(api, base, *lots):  # noqa: F811
    r = movement(api, "adjustment_in", base["main"], base["milk"], str(sum(D(x["quantity"]) for x in lots)), lots)
    assert r.status_code == 200, r.text


def held(api, item, warehouse=None):  # noqa: F811
    rows = api.ok("get", f"/inventory/lots?item_id={item}" + (f"&warehouse_id={warehouse}" if warehouse else ""))["items"]
    return {r["code"]: sum(D(w["quantity"]) for w in r["warehouses"] if warehouse in (None, w["warehouse_id"])) for r in rows}


def lot_id(api, item, code):  # noqa: F811
    return api.ok("get", f"/inventory/lots?item_id={item}&code={code}&in_stock=false")["items"][0]["id"]


def delivery(api, base, item, qty, lots=()):  # noqa: F811
    return api.ok("post", "/sales/documents", {"doc_type": "GR", "customer_id": base["customer"], "lines": [
        {"item_id": item, "quantity": qty, "lots": list(lots)}]}, 201)


def picked(line):
    return {p["code"]: D(p["quantity"]) for p in line["lots"]}


def test_purchase_to_customer_with_expiry_order_and_trace(api, base):  # noqa: F811
    order = api.ok("post", "/purchasing/orders", {"supplier_id": base["supplier"], "warehouse_id": base["main"],
                   "lines": [{"item_id": base["milk"], "quantity": "10", "unit_price": "100"}]}, 201)
    api.ok("post", f"/purchasing/orders/{order['id']}/issue")
    url, line = f"/purchasing/orders/{order['id']}/receipts", {"order_line_id": order["lines"][0]["id"], "quantity": "10"}
    refused(api.post(url, {"lines": []}), 422, "inventory.lots_required")
    refused(api.post(url, {"lines": [{**line, "lots": [lot("L1", "9", day(9))]}]}), 422, "inventory.lots_quantity")
    refused(api.post(url, {"lines": [{**line, "lots": [lot("L1", "10")]}]}), 422, "inventory.expiry_required")
    refused(api.post(url, {"lines": [{**line, "lots": [lot("L1", "10", day(-1))]}]}), 409, "inventory.lot_expired")
    receipt = api.ok("post", url, {"lines": [{**line, "lots": [lot("TARDE", "6", day(90)), lot("CEDO", "4", day(10))]}]}, 201)
    api.ok("post", f"/purchasing/receipts/{receipt['id']}/confirm")
    assert held(api, base["milk"]) == {"CEDO": 4, "TARDE": 6}

    # sem indicar lotes sai primeiro o que expira antes
    gr = api.ok("post", f"/sales/documents/{delivery(api, base, base['milk'], '5')['id']}/issue")
    assert picked(gr["lines"][0]) == {"CEDO": 4, "TARDE": 1}
    assert held(api, base["milk"]) == {"TARDE": 5}
    pdf = api.get(f"/sales/documents/{gr['id']}/pdf")
    text = " ".join("".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf.content)).pages).split())
    assert "CEDO × 4" in text and "TARDE" in text

    trace = api.ok("get", f"/inventory/lots/{lot_id(api, base['milk'], 'CEDO')}")
    assert [(m["party_type"], m["party_name"], m["direction"], D(m["quantity"])) for m in trace["movements"]] == [
        ("supplier", "Fornecedor Um", 1, 4), ("customer", "Cliente Um", -1, 4)]
    assert D(trace["lot"]["quantity"]) == 0

    # anular a guia repõe exactamente os mesmos lotes
    api.ok("post", f"/sales/documents/{gr['id']}/cancel", {"reason": "Engano na entrega"})
    assert held(api, base["milk"]) == {"CEDO": 4, "TARDE": 6}
    kardex = api.ok("get", f"/inventory/stock/kardex?item_id={base['milk']}")
    assert [len(k["lots"]) for k in kardex] == [2, 2, 2]


def test_expired_and_blocked_lots_are_not_sold(api, base):  # noqa: F811
    milk(api, base, lot("VELHO", "3", day(-1)), lot("HOJE", "2", day(0)), lot("BOM", "5", day(60)))
    api.ok("post", f"/inventory/lots/{lot_id(api, base['milk'], 'BOM')}/block", {"reason": "Em análise"})
    stock = api.ok("get", f"/inventory/stock?item_id={base['milk']}")[0]
    assert (D(stock["quantity"]), D(stock["unusable"]), D(stock["available"])) == (10, 8, 2)

    issue = lambda qty, *lots: api.post(f"/sales/documents/{delivery(api, base, base['milk'], qty, lots)['id']}/issue")  # noqa: E731
    refused(issue("3"), 409, "inventory.lots_insufficient")
    refused(issue("1", lot("VELHO")), 409, "inventory.lot_expired")
    refused(issue("1", lot("BOM")), 409, "inventory.lot_blocked")
    refused(movement(api, "out", base["main"], base["milk"], "1", [lot("VELHO")]), 409, "inventory.lot_expired")
    assert issue("2").status_code == 200  # no próprio dia da validade ainda se vende

    # a encomenda só reserva o que se pode entregar
    api.ok("post", f"/inventory/lots/{lot_id(api, base['milk'], 'BOM')}/unblock", {"reason": "Aprovado"})
    ecl = api.ok("post", "/sales/documents", {"doc_type": "ECL", "customer_id": base["customer"],
                 "lines": [{"item_id": base["milk"], "quantity": "8"}]}, 201)
    api.ok("post", f"/sales/documents/{ecl['id']}/issue")
    assert D(api.ok("get", f"/inventory/stock?item_id={base['milk']}")[0]["reserved"]) == 5

    # o expirado retira-se por acerto, se for indicado; nunca é escolhido sozinho
    assert movement(api, "adjustment_out", base["main"], base["milk"], "3", [lot("VELHO", "3")]).status_code == 200
    assert held(api, base["milk"]) == {"BOM": 5}


def test_expiry_alerts_and_correction(api, base):  # noqa: F811
    milk(api, base, lot("V", "1", day(-5)), lot("P", "2", day(20)), lot("L", "3", day(200)))
    rows = api.ok("get", "/inventory/lots/expiring")
    assert [(r["code"], r["days_left"], r["expired"], D(r["value"])) for r in rows] == [("V", -5, True, 100), ("P", 20, False, 200)]
    assert [r["code"] for r in api.ok("get", "/inventory/lots/expiring?days=365")] == ["V", "P", "L"]
    inv = api.ok("get", "/bi/dashboard")["inventory"]
    assert (inv["expired_lots"], inv["expiring_lots"]) == (1, 1)
    api.ok("patch", f"/items/{base['milk']}", {"expiry_alert_days": 10})
    assert [r["code"] for r in api.ok("get", "/inventory/lots/expiring")] == ["V"]

    # o mesmo lote não pode entrar com outra validade; corrige-se no lote, com motivo
    refused(movement(api, "in", base["main"], base["milk"], "1", [lot("L", "1", day(100))]), 409, "inventory.lot_expiry_mismatch")
    url = f"/inventory/lots/{lot_id(api, base['milk'], 'V')}/expiry"
    assert api.patch(url, {"expiry_date": day(50)}).status_code == 422
    fixed = api.ok("patch", url, {"expiry_date": day(50), "reason": "Data mal lida"})
    assert (fixed["expiry_date"], fixed["expired"]) == (day(50), False)


def test_serial_numbers_are_unique_and_follow_the_unit(api, base):  # noqa: F811
    phone, serials = base["phone"], [lot("SN1"), lot("SN2"), lot("SN3")]
    refused(movement(api, "in", base["main"], phone, "2", [lot("SN1", "2")]), 422, "inventory.serial_quantity")
    refused(movement(api, "in", base["main"], phone, "2", [lot("SN1"), lot("SN1")]), 422, "inventory.lot_repeated")
    assert movement(api, "in", base["main"], phone, "3", serials).status_code == 200
    refused(movement(api, "in", base["shop"], phone, "1", [lot("SN1")]), 409, "inventory.serial_in_stock")

    body = {"source_warehouse_id": base["main"], "dest_warehouse_id": base["shop"]}
    refused(api.post("/inventory/transfers", {**body, "lines": [{"item_id": phone, "quantity": "1"}]}), 422, "inventory.lots_required")
    tr = api.ok("post", "/inventory/transfers", {**body, "lines": [{"item_id": phone, "quantity": "1", "lots": [lot("SN2")]}]}, 201)
    api.ok("post", f"/inventory/transfers/{tr['id']}/dispatch")
    assert held(api, phone, base["main"]) == {"SN1": 1, "SN3": 1}
    api.ok("post", f"/inventory/transfers/{tr['id']}/receive")
    assert held(api, phone, base["shop"]) == {"SN2": 1}

    # a guia não adivinha a série; e a série tem de estar no armazém de onde sai
    refused(api.post(f"/sales/documents/{delivery(api, base, phone, '1')['id']}/issue"), 422, "inventory.lots_required")
    refused(api.post(f"/sales/documents/{delivery(api, base, phone, '1', [lot('SN2')])['id']}/issue"), 409, "inventory.insufficient_stock")
    refused(api.post(f"/sales/documents/{delivery(api, base, phone, '1', [lot('XX')])['id']}/issue"), 422, "inventory.lot_not_found")
    api.ok("post", f"/sales/documents/{delivery(api, base, phone, '1', [lot('SN1')])['id']}/issue")
    assert held(api, phone) == {"SN2": 1, "SN3": 1}
    assert movement(api, "in", base["main"], phone, "1", [lot("SN1")]).status_code == 200  # vendida, pode voltar


def test_same_serial_cannot_enter_twice_at_the_same_time(api, base, monkeypatch):  # noqa: F811
    phone = base["phone"]
    movement(api, "in", base["main"], phone, "1", [lot("SN1")])
    movement(api, "out", base["main"], phone, "1", [lot("SN1")])  # a série já existe, sem stock
    a = movement(api, "in", base["main"], phone, "1", [lot("SN1")], confirm=False).json()["id"]
    b = movement(api, "in", base["shop"], phone, "1", [lot("SN1")], confirm=False).json()["id"]
    original, done = inventory.lots.find, []

    def find(db, item, code):  # o segundo pedido corre depois de o primeiro ter lido a série
        found = original(db, item, code)
        if not done:
            done.append(None)
            done[0] = api.post(f"/inventory/movements/{b}/confirm").status_code
        return found

    monkeypatch.setattr(inventory.lots, "find", find)
    r = api.post(f"/inventory/movements/{a}/confirm")
    assert done == [200] and r.status_code == 409, r.text
    assert held(api, phone) == {"SN1": 1}


def test_two_deliveries_cannot_take_the_same_lot(api, base, monkeypatch):  # noqa: F811
    milk(api, base, lot("A", "5", day(30)))
    a, b = (movement(api, "out", base["main"], base["milk"], "4", confirm=False).json()["id"] for _ in range(2))
    other = interleave(monkeypatch, inventory, "allocate_number", lambda: api.post(f"/inventory/movements/{b}/confirm"))
    r = api.post(f"/inventory/movements/{a}/confirm")
    assert sorted((r.status_code, other[0].status_code)) == [200, 409]
    assert held(api, base["milk"]) == {"A": 1}


def test_count_compares_lot_by_lot(api, base, client, org_a):  # noqa: F811
    milk(api, base, lot("A", "5", day(30)), lot("B", "5", day(60)))
    count = api.ok("post", "/inventory/counts", {"warehouse_id": base["main"], "item_ids": [base["milk"]]}, 201)
    url = f"/inventory/counts/{count['id']}"
    assert picked({"lots": count["lines"][0]["system_lots"]}) == {"A": 5, "B": 5}
    entry = {"item_id": base["milk"], "counted_qty": "10"}
    refused(api.post(f"{url}/record", {"counts": [entry]}), 422, "inventory.lots_required")
    refused(api.post(f"{url}/record", {"counts": [{**entry, "lots": [lot("C", "10")]}]}), 422, "inventory.expiry_required")
    # o total bate certo, mas os lotes não: tem de haver acerto, e não o pode aprovar quem contou
    counted = [lot("A", "2"), lot("B", "5"), lot("C", "3", day(90))]
    line = api.ok("post", f"{url}/record", {"counts": [{**entry, "lots": counted}]})["lines"][0]
    assert D(line["difference"]) == 0
    refused(api.post(f"{url}/approve"), 409, "inventory.segregation")
    api.ok("post", "/users", {"email": "gestor@a.example.com", "full_name": "Gestor", "password": PASSWORD,
                              "is_tenant_admin": True}, 201)
    other = Api(client, {**login(client, "gestor@a.example.com"), "X-Company-Id": org_a["company_id"]})
    done = other.ok("post", f"{url}/approve")
    assert held(api, base["milk"]) == {"A": 2, "B": 5, "C": 3}
    fix = api.ok("get", f"/inventory/movements/{done['adjustment_movement_id']}")
    assert [(ln["direction"], picked(ln)) for ln in fix["lines"]] == [(1, {"C": 3}), (-1, {"A": 3})]


def test_customer_and_supplier_returns_keep_the_lot(api, base):  # noqa: F811
    milk(api, base, lot("A", "3", day(10)), lot("B", "5", day(60)))
    gr = api.ok("post", f"/sales/documents/{delivery(api, base, base['milk'], '4')['id']}/issue")  # A×3 + B×1
    ft = api.ok("post", f"/sales/documents/{gr['id']}/convert", {"target_type": "FT"}, 201)
    ft = api.ok("post", f"/sales/documents/{ft['id']}/issue")
    ret = api.ok("post", "/sales/returns", {"source_document_id": ft["id"], "reason": "Embalagem danificada",
                 "lines": [{"source_line_id": ft["lines"][0]["id"], "quantity": "2"}]}, 201)
    for step in ("approve", "receive"):
        api.ok("post", f"/sales/returns/{ret['id']}/{step}")
    url, line = f"/sales/returns/{ret['id']}/inspect", {"line_id": ret["lines"][0]["id"], "accepted_quantity": "2"}
    refused(api.post(url, {"lines": []}), 422, "inventory.lots_required")  # não se sabe qual dos dois voltou
    refused(api.post(url, {"lines": [{**line, "lots": [lot("Z", "2", day(9))]}]}), 422, "sales.return_lot")
    api.ok("post", url, {"lines": [{**line, "lots": [lot("A", "2")]}]})
    assert held(api, base["milk"]) == {"A": 2, "B": 4}
    assert [m["party_type"] for m in api.ok("get", f"/inventory/lots/{lot_id(api, base['milk'], 'A')}")["movements"]] == [
        None, "customer", "customer"]

    back = api.ok("post", "/purchasing/returns", {"supplier_id": base["supplier"], "lines": [
        {"item_id": base["milk"], "quantity": "2", "unit_price": "100", "lots": [lot("B", "2")]}]}, 201)
    assert picked(api.ok("post", f"/purchasing/returns/{back['id']}/confirm")["lines"][0]) == {"B": 2}
    assert held(api, base["milk"]) == {"A": 2, "B": 2}


def test_tracking_rules_on_the_item(api, base):  # noqa: F811
    chair, url = base["chair"], f"/items/{base['chair']}"
    refused(movement(api, "in", base["main"], chair, "5", [lot("A", "5")]), 422, "inventory.lots_not_tracked")
    refused(api.patch(url, {"expiry_control": True}), 422, "masterdata.expiry_needs_lot")
    assert movement(api, "in", base["main"], chair, "5").status_code == 200
    refused(api.patch(url, {"tracking": "lot"}), 409, "masterdata.tracking_with_stock")
    assert api.ok("patch", url, {"description": "Outra", "tracking": "none"})["description"] == "Outra"
    old = delivery(api, base, chair, "2")
    api.ok("post", f"/sales/documents/{old['id']}/issue")
    movement(api, "adjustment_out", base["main"], chair, "3")
    assert api.ok("patch", url, {"tracking": "lot"})["tracking"] == "lot"
    refused(movement(api, "in", base["main"], chair, "5"), 422, "inventory.lots_required")
    # só a guia leva lotes
    refused(api.post("/sales/documents", {"doc_type": "FT", "customer_id": base["customer"], "lines": [
        {"item_id": base["milk"], "quantity": "1", "lots": [lot("A")]}]}), 422, "sales.lots_only_delivery")


def test_lots_belong_to_their_company(api, base, client, org_b):  # noqa: F811
    milk(api, base, lot("A", "1", day(5)))
    other = Api(client, {**login(client, org_b["admin_email"]), "X-Company-Id": org_b["company_id"]})
    lid = lot_id(api, base["milk"], "A")
    assert other.ok("get", "/inventory/lots?in_stock=false")["items"] == [] == other.ok("get", "/inventory/lots/expiring?days=90")
    assert other.get(f"/inventory/lots/{lid}").status_code == 404
    assert other.post(f"/inventory/lots/{lid}/block", {"reason": "Intruso"}).status_code == 404
