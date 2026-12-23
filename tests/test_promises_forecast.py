"""Promessas de pagamento e previsão de caixa."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.clock import today
from app.models import OpenItem, PaymentPromise
from tests.test_accounts import _issue_ft, api, base  # noqa: F401

D = Decimal


def _day(days):
    return (today() + timedelta(days=days)).isoformat()


@pytest.fixture()
def invoice(api, base):  # noqa: F811
    """Factura de 11.400,00 a 30 dias."""
    _issue_ft(api, base)
    return api.ok("get", "/accounts/open-items?kind=receivable")["items"][0]


def _promise(api, invoice, amount, days, code=201):  # noqa: F811
    r = api.post("/accounts/promises", {"open_item_id": invoice["id"], "amount": amount, "promised_date": _day(days)})
    assert r.status_code == code, r.text
    return r.json()


def _receive(api, invoice, amount):  # noqa: F811
    api.ok("post", "/accounts/receipts", {"party_id": invoice["party_id"], "amount": amount,
           "allocations": [{"open_item_id": invoice["id"], "amount": amount}]}, 201)


def _states(api):  # noqa: F811
    return [(D(p["amount"]), p["status"], D(p["missing"])) for p in api.ok("get", "/accounts/promises")["items"]]


def _forecast(api, query=""):  # noqa: F811
    data = api.ok("get", f"/treasury/forecast{query}")
    return next(c for c in data["currencies"] if c["currency"] == "AOA")


def _account(api, balance="1000"):  # noqa: F811
    return api.ok("post", "/treasury/accounts", {"code": "BCO", "name": "Banco", "account_type": "bank",
                                                "opening_balance": balance}, 201)


def test_instalments_are_met_in_date_order(api, invoice):  # noqa: F811
    _promise(api, invoice, "5000", 5)
    _promise(api, invoice, "6000", 10)
    assert _promise(api, invoice, "500", 12, 409)["error"]["code"] == "accounts.promise_amount"  # passava o saldo
    _receive(api, invoice, "7000")
    assert _states(api) == [(D(5000), "kept", D(0)), (D(6000), "pending", D(4000))]
    _receive(api, invoice, "4400")
    assert [s for _, s, _ in _states(api)] == ["kept", "kept"]
    assert api.ok("get", "/accounts/promises?status=pending")["total"] == 0


def test_broken_promise_is_replaced_by_a_new_one(api, invoice, session_factory):  # noqa: F811
    first = _promise(api, invoice, "11400", 1)
    with session_factory() as db:
        promise = db.get(PaymentPromise, first["id"])
        promise.made_on, promise.promised_date = today() - timedelta(days=9), today() - timedelta(days=2)
        db.commit()
    assert _states(api) == [(D(11400), "broken", D(11400))]
    second = _promise(api, invoice, "11400", 7)
    _receive(api, invoice, "11400")
    assert [s for _, s, _ in _states(api)] == ["kept", "kept"]  # não exige pagar duas vezes
    done = api.ok("post", f"/accounts/promises/{second['id']}/cancel", {"reason": "Engano"})
    assert done["status"] == "cancelled"
    assert _promise(api, invoice, "1", 3, 422)["error"]["code"] == "accounts.promise_document"  # já está paga


def test_forecast_uses_due_dates_promises_and_planned_items(api, base, invoice):  # noqa: F811
    _account(api)
    assert D(_forecast(api, "?days=20")["closing_balance"]) == 1000  # a factura só vence daqui a 30 dias
    _promise(api, invoice, "4000", 3)
    supplier = base["supplier"]["id"]
    bill = api.ok("post", "/purchasing/invoices", {
        "supplier_id": supplier, "supplier_invoice_number": "F-1", "invoice_date": today().isoformat(), "due_date": _day(2),
        "lines": [{"item_id": base["goods"]["id"], "quantity": "1", "unit_price": "2000"}]}, 201)
    api.ok("post", f"/purchasing/invoices/{bill['id']}/validate")
    api.ok("post", "/treasury/forecast/items", {"description": "Renda", "direction": -1, "amount": "500",
                                               "first_date": today().isoformat(), "recurrence": "monthly"}, 201)

    f = _forecast(api, "?days=40&period=day")
    assert f["first_negative_date"] == _day(2)  # 1000 − 500 − 2280
    by_day = {p["start"]: p for p in f["periods"]}
    assert len(by_day) == 40
    assert D(by_day[_day(0)]["balance"]) == 500 and D(by_day[_day(2)]["balance"]) == D("-1780")
    assert D(by_day[_day(3)]["by_source"]["promises"]) == 4000
    assert D(by_day[_day(30)]["by_source"]["receivables"]) == 7400  # só o que não foi prometido
    planned = sum(D(p["by_source"].get("planned", 0)) for p in f["periods"])
    assert D(f["closing_balance"]) == 1000 + 11400 - 2280 + planned and planned in (D(-500), D(-1000))

    weekly = _forecast(api, "?days=40")
    assert weekly["closing_balance"] == f["closing_balance"] and weekly["first_negative_date"] == _day(2)
    assert weekly["periods"][-1]["end"] == _day(39)


def test_overdue_debt_and_credits(api, base, invoice, session_factory):  # noqa: F811
    _account(api)
    api.ok("post", "/accounts/receipts", {"party_id": invoice["party_id"], "amount": "1400"}, 201)  # adiantamento
    assert D(_forecast(api, "?days=60")["closing_balance"]) == 1000 + 10000
    with session_factory() as db:
        db.get(OpenItem, invoice["id"]).due_date = today() - timedelta(days=1)
        db.commit()
    f = _forecast(api, "?days=60")
    assert D(f["closing_balance"]) == 1000 and D(f["overdue_receivables"]) == 10000
    _promise(api, invoice, "3000", 4)
    f = _forecast(api, "?days=60")
    assert D(f["closing_balance"]) == 4000 and D(f["overdue_receivables"]) == 7000


def test_orders_only_when_asked_and_monthly_limits(api, base):  # noqa: F811
    _account(api)
    order = api.ok("post", "/purchasing/orders", {
        "supplier_id": base["supplier"]["id"], "warehouse_id": base["principal"], "payment_terms_days": 10,
        "lines": [{"item_id": base["goods"]["id"], "quantity": "1", "unit_price": "100"}]}, 201)
    api.ok("post", f"/purchasing/orders/{order['id']}/issue")
    assert D(_forecast(api)["closing_balance"]) == 1000
    assert D(_forecast(api, "?include_orders=true")["closing_balance"]) == D("886")

    item = {"description": "Salários", "direction": -1, "amount": "10", "first_date": f"{today().year}-01-31",
            "recurrence": "monthly", "end_date": f"{today().year}-01-01"}
    assert api.post("/treasury/forecast/items", item).status_code == 422
    created = api.ok("post", "/treasury/forecast/items", {**item, "end_date": None}, 201)
    f = _forecast(api, "?days=366&period=month")
    assert D(f["closing_balance"]) == 1000 - 120  # 12 meses, também nos que não têm dia 31
    assert api.c.delete(f"/api/v1/treasury/forecast/items/{created['id']}", headers=api.h).status_code == 204
    assert api.ok("get", "/treasury/forecast/items") == []
