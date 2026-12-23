"""Câmbio nos lançamentos, no stock, no limite de crédito e nos painéis."""

import threading
import time
from datetime import timedelta
from decimal import Decimal

from app.core.clock import today
from app.models import DomainEvent, OpenItem
from app.services import accounts
from tests.test_accounts import YEAR, api, base  # noqa: F401 — fixtures partilhadas

D = Decimal
USD = {"currency": "USD", "exchange_rate": "900"}


def _code(r, status, code):
    assert r.status_code == status and r.json()["error"]["code"] == code, r.text


def _draft(api, base, price="100", qty="1", **extra):  # noqa: F811
    return api.ok("post", "/sales/documents", {
        "doc_type": "FT", "customer_id": base["customer"]["id"],
        "lines": [{"item_id": base["goods"]["id"], "quantity": qty, "unit_price": price}], **extra}, 201)


def _issue(api, base, *args, **extra):  # noqa: F811
    return api.ok("post", f"/sales/documents/{_draft(api, base, *args, **extra)['id']}/issue")


def _purchase(api, base, number, **extra):  # noqa: F811
    inv = api.ok("post", "/purchasing/invoices", {
        "supplier_id": base["supplier"]["id"], "supplier_invoice_number": number,
        "lines": [{"item_id": base["goods"]["id"], "quantity": "1", "unit_price": "100"}], **extra}, 201)
    return api.ok("post", f"/purchasing/invoices/{inv['id']}/validate")


def _tb(api):  # noqa: F811
    api.ok("post", "/accounting/sync")
    return {r["account_code"]: D(r["balance"]) for r in api.ok("get", "/accounting/trial-balance")}


def test_foreign_documents_are_posted_in_base_currency(api, base):  # noqa: F811
    _issue(api, base, **USD)  # 114 USD
    _purchase(api, base, "F/1", **USD)
    tb = _tb(api)
    assert (tb["31"], tb["71"], tb["3431"]) == (102600, -90000, -12600)
    assert (tb["32"], tb["61"], tb["3432"]) == (-102600, 90000, 12600)

    r = api.ok("post", "/accounts/receipts", {"party_id": base["customer"]["id"], "amount": "114", **USD}, 201)
    assert D(r["exchange_rate"]) == 900
    assert (_tb(api)["31"], _tb(api)["12"]) == (0, 102600)
    api.ok("post", f"/accounts/settlements/{r['id']}/reverse", {"reason": "Engano"})
    assert (_tb(api)["31"], _tb(api)["12"]) == (102600, 0)


def test_rounding_keeps_entries_balanced(api, base):  # noqa: F811
    _issue(api, base, "33.33", currency="USD", exchange_rate="912.345678")
    tb = _tb(api)
    assert tb["31"] > 30000 and sum(tb.values()) == 0


def test_rate_comes_from_the_table_or_is_required(api, base):  # noqa: F811
    body = {"party_id": base["customer"]["id"], "amount": "10", "currency": "USD"}
    _code(api.post("/accounts/receipts", body), 422, "exchange.not_found")
    r = api.post("/purchasing/invoices", {
        "supplier_id": base["supplier"]["id"], "supplier_invoice_number": "F/9", "currency": "USD",
        "lines": [{"item_id": base["goods"]["id"], "quantity": "1", "unit_price": "1"}]})
    _code(r, 422, "exchange.not_found")  # antes assumia câmbio 1
    api.ok("post", "/exchange-rates", {"currency": "USD", "rate": "850"}, 201)
    assert D(api.ok("post", "/accounts/receipts", body, 201)["exchange_rate"]) == 850


def test_old_event_without_rate_waits_for_one(api, base, session_factory):  # noqa: F811
    _purchase(api, base, "F/1", **USD)
    with session_factory() as db:
        ev = db.query(DomainEvent).filter_by(event_type="PurchaseInvoiceValidated").one()
        ev.payload = {k: v for k, v in ev.payload.items() if k != "exchange_rate"}
        db.commit()
    assert "32" not in _tb(api)
    api.ok("post", "/exchange-rates", {"currency": "USD", "rate": "800"}, 201)
    assert _tb(api)["32"] == -91200


def test_goods_from_foreign_order_enter_stock_in_base_currency(api, base):  # noqa: F811
    order = api.ok("post", "/purchasing/orders", {
        "supplier_id": base["supplier"]["id"], "warehouse_id": base["principal"], **USD,
        "lines": [{"item_id": base["goods"]["id"], "quantity": "2", "unit_price": "10"}]}, 201)
    api.ok("post", f"/purchasing/orders/{order['id']}/issue")
    rec = api.ok("post", f"/purchasing/orders/{order['id']}/receipts", {}, 201)
    api.ok("post", f"/purchasing/receipts/{rec['id']}/confirm")
    row = api.ok("get", f"/inventory/stock?item_id={base['goods']['id']}")
    row = (row["items"] if isinstance(row, dict) else row)[0]
    assert D(row["avg_cost"]) == 9000


def test_credit_limit_converts_other_currencies(api, base):  # noqa: F811
    url = f"/customers/{base['customer']['id']}"
    api.ok("patch", url, {"credit_limit": "150000"})  # em AOA
    _issue(api, base, **USD)  # 102 600 AOA
    _code(api.post(f"/sales/documents/{_draft(api, base, **USD)['id']}/issue"), 409, "sales.credit_limit")
    _issue(api, base, "1000", "40")  # 45 600 AOA: ainda cabe


def test_credit_limit_in_the_customers_currency(api, base):  # noqa: F811
    api.ok("patch", f"/customers/{base['customer']['id']}", {"credit_limit": "200", "currency": "USD"})
    _issue(api, base, **USD)  # 114 USD, sem precisar de taxa registada
    _code(api.post(f"/sales/documents/{_draft(api, base, **USD)['id']}/issue"), 409, "sales.credit_limit")
    api.ok("post", "/exchange-rates", {"currency": "USD", "rate": "900"}, 201)
    _issue(api, base, "50000", currency="AOA")  # 57 000 AOA = 63,33 USD
    _code(api.post(f"/sales/documents/{_draft(api, base, '50000', currency='AOA')['id']}/issue"), 409, "sales.credit_limit")


def test_simultaneous_invoices_respect_the_credit_limit(api, base, monkeypatch):  # noqa: F811
    api.ok("patch", f"/customers/{base['customer']['id']}", {"credit_limit": "15000"})
    drafts = [_draft(api, base, "1000", "10")["id"] for _ in range(2)]  # 11 400 cada: só cabe uma
    original, results = accounts.credit_exposure, []

    def slow(*args):
        value = original(*args)
        time.sleep(0.6)  # dá tempo à outra factura de ler o saldo antigo, se nada a impedir
        return value

    monkeypatch.setattr(accounts, "credit_exposure", slow)
    threads = [threading.Thread(target=lambda d=d: results.append(api.post(f"/sales/documents/{d}/issue"))) for d in drafts]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(r.status_code for r in results) == [200, 409], [r.text for r in results]
    assert api.ok("get", "/accounts/open-items?kind=receivable")["total"] == 1


def test_dashboard_and_reports_use_base_currency(api, base, org_a, session_factory):  # noqa: F811
    mov = api.ok("post", "/inventory/movements", {"movement_type": "in", "warehouse_id": base["principal"], "lines": [
        {"item_id": base["goods"]["id"], "quantity": "5", "unit_cost": "600"}]}, 201)
    api.ok("post", f"/inventory/movements/{mov['id']}/confirm")
    _issue(api, base, **USD)
    _purchase(api, base, "F/1", **USD)
    d = api.ok("get", "/bi/dashboard")
    assert [D(x) for x in (d["sales"]["net_total"], d["purchases"]["total"], d["receivables"]["open"],
                           d["payables"]["open"])] == [102600] * 4
    assert d["missing_rates"] == []
    assert sum(D(m["total"]) for m in api.ok("get", f"/bi/sales-monthly?year={YEAR}")["months"]) == 102600
    totals = api.ok("get", f"/sales/reports/summary?date_from={YEAR}-01-01&date_to={YEAR}-12-31")["totals"]
    assert D(totals["cost"]) == 600  # o custo do stock não volta a ser multiplicado pelo câmbio

    with session_factory() as db:
        db.add(OpenItem(tenant_id=org_a["tenant_id"], company_id=org_a["company_id"], kind="receivable",
                        party_type="customer", party_id=base["customer"]["id"], source_doc_type="FT", source_doc_id="x",
                        issue_date=today() - timedelta(days=1), currency="EUR", original_amount=D(5)))
        db.commit()
    d = api.ok("get", "/bi/dashboard")
    assert d["missing_rates"] == ["EUR"] and D(d["receivables"]["open"]) == 102600
