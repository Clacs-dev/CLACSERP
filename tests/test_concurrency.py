"""Operações simultâneas sobre stock, saldos e documentos (doc. mestre §13.3, §17.2).

`interleave` torna a corrida determinística: o primeiro pedido já leu os dados quando o segundo corre
do princípio ao fim. O primeiro tem então de falhar com 409, sem deixar nada gravado.
"""

from decimal import Decimal

import pytest

from app.services import accounts, inventory, purchasing, treasury
from tests.test_purchasing import _order, api, setup  # noqa: F401 — fixtures partilhadas

D = Decimal


def interleave(monkeypatch, module, name, action):
    """Na primeira chamada a module.name corre `action` (o pedido concorrente) antes de continuar."""
    original, results = getattr(module, name), []

    def wrapper(*args, **kwargs):
        if not results:
            results.append(None)
            results[0] = action()
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, wrapper)
    return results


def _conflict(response, code="concurrency.conflict"):
    assert response.status_code == 409 and response.json()["error"]["code"] == code, response.text


def _movement(api, setup, kind, qty):  # noqa: F811
    return api.ok("post", "/inventory/movements", {
        "movement_type": kind, "warehouse_id": setup["principal"],
        "lines": [{"item_id": setup["goods"]["id"], "quantity": qty, "unit_cost": "600"}]}, 201)


def _stock(api, setup):  # noqa: F811
    rows = api.ok("get", f"/inventory/stock?warehouse_id={setup['principal']}&item_id={setup['goods']['id']}")
    return D(rows[0]["quantity"])


@pytest.fixture()
def stock10(api, setup):  # noqa: F811
    api.ok("post", f"/inventory/movements/{_movement(api, setup, 'in', '10')['id']}/confirm")
    return setup


def test_two_withdrawals_cannot_take_the_same_stock(api, stock10, monkeypatch):  # noqa: F811
    first, second = _movement(api, stock10, "out", "8"), _movement(api, stock10, "out", "8")
    other = interleave(monkeypatch, inventory, "allocate_number",
                       lambda: api.post(f"/inventory/movements/{second['id']}/confirm"))
    r = api.post(f"/inventory/movements/{first['id']}/confirm")
    assert other[0].status_code == 200
    _conflict(r)
    assert _stock(api, stock10) == 2
    # repetir é seguro e mostra a razão verdadeira
    _conflict(api.post(f"/inventory/movements/{first['id']}/confirm"), "inventory.insufficient_stock")
    assert api.ok("get", f"/inventory/movements/{first['id']}")["status"] == "draft"


def test_same_movement_confirmed_twice_moves_stock_once(api, stock10, monkeypatch):  # noqa: F811
    url = f"/inventory/movements/{_movement(api, stock10, 'out', '3')['id']}/confirm"
    other = interleave(monkeypatch, inventory, "allocate_number", lambda: api.post(url))
    _conflict(api.post(url))
    assert other[0].status_code == 200 and _stock(api, stock10) == 7
    assert api.ok("post", url)["doc_number"] == other[0].json()["doc_number"]  # repetir devolve o já confirmado


def test_goods_receipt_confirmed_twice_enters_stock_once(api, setup, monkeypatch):  # noqa: F811
    order = _order(api, setup)
    receipt = api.ok("post", f"/purchasing/orders/{order['id']}/receipts", {"lines": []}, 201)
    url = f"/purchasing/receipts/{receipt['id']}/confirm"
    other = interleave(monkeypatch, inventory, "stock_in", lambda: api.post(url))
    _conflict(api.post(url))
    assert other[0].status_code == 200 and _stock(api, setup) == 10
    assert D(api.ok("get", f"/purchasing/orders/{order['id']}")["lines"][0]["qty_received"]) == 10


def test_two_invoices_cannot_bill_the_same_order_quantity(api, setup, monkeypatch):  # noqa: F811
    order = _order(api, setup)
    invoices = [api.ok("post", "/purchasing/invoices", {
        "supplier_id": setup["supplier"]["id"], "supplier_invoice_number": n, "order_id": order["id"]}, 201)
        for n in ("F-1", "F-2")]
    other = interleave(monkeypatch, purchasing, "_check_invoice_pending",
                       lambda: api.post(f"/purchasing/invoices/{invoices[1]['id']}/validate"))
    _conflict(api.post(f"/purchasing/invoices/{invoices[0]['id']}/validate"))
    assert other[0].status_code == 200
    assert D(api.ok("get", f"/purchasing/orders/{order['id']}")["lines"][0]["qty_invoiced"]) == 10
    assert api.ok("get", f"/accounts/open-items?party_id={setup['supplier']['id']}")["total"] == 1


def test_two_payments_cannot_spend_the_same_cash(api, monkeypatch):  # noqa: F811
    cash = api.ok("post", "/treasury/accounts", {"code": "CX9", "name": "Caixa", "account_type": "cash",
                                                 "opening_balance": "100"}, 201)
    first, second = (api.ok("post", "/treasury/movements", {
        "account_id": cash["id"], "direction": "out", "amount": "80"}, 201) for _ in range(2))
    other = interleave(monkeypatch, treasury, "_num",
                       lambda: api.post(f"/treasury/movements/{second['id']}/confirm"))
    _conflict(api.post(f"/treasury/movements/{first['id']}/confirm"))
    assert other[0].status_code == 200
    assert D(api.ok("get", f"/treasury/accounts/{cash['id']}")["current_balance"]) == 20


def test_two_receipts_cannot_settle_the_same_document(api, setup, monkeypatch):  # noqa: F811
    order = _order(api, setup)
    invoice = api.ok("post", "/purchasing/invoices", {
        "supplier_id": setup["supplier"]["id"], "supplier_invoice_number": "F-1", "order_id": order["id"]}, 201)
    api.ok("post", f"/purchasing/invoices/{invoice['id']}/validate")
    item_url = f"/accounts/open-items?party_id={setup['supplier']['id']}&only_open=false"
    item = api.ok("get", item_url)["items"][0]
    body = {"allocations": [{"open_item_id": item["id"], "amount": item["original_amount"]}]}
    first, second = (api.ok("post", "/accounts/payments", {
        "party_id": setup["supplier"]["id"], "amount": item["original_amount"]}, 201) for _ in range(2))
    other = interleave(monkeypatch, accounts, "_log",
                       lambda: api.post(f"/accounts/settlements/{second['id']}/allocate", body))
    _conflict(api.post(f"/accounts/settlements/{first['id']}/allocate", body))
    assert other[0].status_code == 200
    assert api.ok("get", item_url)["items"][0]["settled_amount"] == item["original_amount"]
    assert D(api.ok("get", f"/accounts/settlements/{first['id']}")["allocated_amount"]) == 0


def _payments(api, setup):  # noqa: F811
    return api.ok("get", f"/accounts/settlements?party_id={setup['supplier']['id']}")["total"]


def test_double_click_with_same_key_pays_once(api, setup, monkeypatch):  # noqa: F811
    """O segundo clique chega enquanto o primeiro ainda corre: não pode executar outra vez."""
    def pay():
        return api.c.post("/api/v1/accounts/payments", headers={**api.h, "Idempotency-Key": "duplo-clique"},
                          json={"party_id": setup["supplier"]["id"], "amount": "500"})

    other = interleave(monkeypatch, accounts, "_party", lambda: pay())
    first = pay()
    assert first.status_code == 201
    _conflict(other[0], "idempotency.in_progress")
    replay = pay()
    assert replay.headers["x-idempotent-replay"] == "true" and replay.json()["id"] == first.json()["id"]
    assert _payments(api, setup) == 1


def test_failed_request_frees_the_key(api, setup):  # noqa: F811
    headers = {**api.h, "Idempotency-Key": "k-1"}
    body = {"party_id": "nao-existe", "amount": "500"}
    assert api.c.post("/api/v1/accounts/payments", headers=headers, json=body).status_code == 422
    body["party_id"] = setup["supplier"]["id"]
    assert api.c.post("/api/v1/accounts/payments", headers=headers, json=body).status_code == 201


def test_abandoned_key_does_not_block_forever(api, setup, session_factory):  # noqa: F811
    """Servidor reiniciado a meio do pedido: passado o prazo, a chave volta a servir."""
    from datetime import timedelta

    from app.models import IdempotencyKey
    from app.models.base import utcnow
    with session_factory() as db:
        db.add(IdempotencyKey(key=f"{api.h['X-Company-Id']}:velha", method="POST", path="/x", status_code=0,
                              created_at=utcnow() - timedelta(hours=1)))
        db.commit()
    r = api.c.post("/api/v1/accounts/payments", headers={**api.h, "Idempotency-Key": "velha"},
                   json={"party_id": setup["supplier"]["id"], "amount": "500"})
    assert r.status_code == 201, r.text
