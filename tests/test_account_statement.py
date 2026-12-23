"""Extracto de conta por cliente e fornecedor (doc. mestre §5.6)."""

from datetime import date, timedelta
from decimal import Decimal

from app.core.clock import today
from app.models import OpenItem, Settlement
from tests.conftest import login
from tests.test_accounts import _issue_ft, _receivable, api, base  # noqa: F401 — fixtures partilhadas

D = Decimal


def _st(api, party, **params):  # noqa: F811
    query = "&".join(f"{k}={v}" for k, v in {"party_id": party["id"], **params}.items())
    return api.ok("get", f"/accounts/statement?{query}")


def _seed(session_factory, org, party_id, rows, kind="receivable"):
    """rows: (tipo, dia, valor, moeda); tipo «doc» ou «pag»."""
    with session_factory() as db:
        for n, (what, day, amount, currency) in enumerate(rows):
            common = dict(tenant_id=org["tenant_id"], company_id=org["company_id"], party_id=party_id, currency=currency,
                          party_type="customer" if kind == "receivable" else "supplier")
            if what == "doc":
                db.add(OpenItem(**common, kind=kind, source_doc_type="FT" if kind == "receivable" else "VFT",
                                source_doc_id=f"d{n}", source_doc_number=f"D/{n}", issue_date=day, original_amount=D(amount)))
            else:
                db.add(Settlement(**common, kind="receipt" if kind == "receivable" else "payment", doc_number=f"P/{n}",
                                  settlement_date=day, amount=D(amount), status=what))
        db.commit()


def test_statement_matches_open_items_and_shows_reversal(api, base):  # noqa: F811
    _issue_ft(api, base)
    item = _receivable(api, base)
    ids = [api.ok("post", "/accounts/receipts", {
        "party_id": base["customer"]["id"], "amount": a, "allocations": [{"open_item_id": item["id"], "amount": a}]}, 201)["id"]
        for a in ("5000.00", "400.00")]
    api.ok("post", "/accounts/receipts", {"party_id": base["customer"]["id"], "amount": "100.00"}, 201)  # adiantamento
    api.ok("post", f"/accounts/settlements/{ids[1]}/reverse", {"reason": "Engano"})

    st = _st(api, base["customer"])
    sec = st["currencies"][0]
    assert [(D(ln["debit"]), D(ln["credit"]), D(ln["balance"])) for ln in sec["lines"]] == [
        (11400, 0, 11400), (0, 5000, 6400), (0, 400, 6000), (0, 100, 5900), (400, 0, 6300)]
    assert sec["lines"][-1]["description"] == "Estorno: Engano"
    open_balance = D(api.ok("get", "/accounts/balances?kind=receivable")[0]["balance"])
    assert D(sec["closing_balance"]) == open_balance - 100 == 6300
    assert D(sec["total_debit"]) - D(sec["total_credit"]) == 6300

    r = api.get(f"/accounts/statement.pdf?party_id={base['customer']['id']}")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.content[:4] == b"%PDF"


def test_period_opening_balance_and_currencies(api, base, org_a, session_factory):  # noqa: F811
    y = today().year
    _seed(session_factory, org_a, base["customer"]["id"], [
        ("doc", date(y - 1, 6, 1), "1000", "AOA"), ("confirmed", date(y - 1, 7, 1), "300", "AOA"),
        ("doc", date(y, 1, 1), "50", "AOA"), ("doc", date(y - 1, 1, 1), "20", "USD"),
        ("pending_approval", date(y, 1, 1), "999", "AOA"), ("doc", today() + timedelta(days=400), "7", "EUR")])
    st = _st(api, base["customer"], date_to=f"{y}-01-31")
    assert st["date_from"] == f"{y}-01-01" and [s["currency"] for s in st["currencies"]] == ["AOA", "USD"]
    aoa, usd = st["currencies"]
    assert (D(aoa["opening_balance"]), len(aoa["lines"]), D(aoa["closing_balance"])) == (700, 1, 750)
    assert (D(usd["opening_balance"]), usd["lines"], D(usd["closing_balance"])) == (20, [], 20)
    r = api.get(f"/accounts/statement?party_id={base['customer']['id']}&date_from={y}-02-01&date_to={y}-01-01")
    assert r.status_code == 422 and r.json()["error"]["code"] == "accounts.bad_period"


def test_supplier_side_is_mirrored(api, base, org_a, session_factory):  # noqa: F811
    _seed(session_factory, org_a, base["supplier"]["id"],
          [("doc", today(), "800", "AOA"), ("doc", today(), "-50", "AOA"), ("confirmed", today(), "500", "AOA")], "payable")
    sec = _st(api, base["supplier"], kind="payable")["currencies"][0]
    assert D(sec["total_credit"]) == 800 and D(sec["total_debit"]) == 550 and D(sec["closing_balance"]) == 250


def test_empty_statement_isolation_and_strange_names(api, base, client, org_b):  # noqa: F811
    assert _st(api, base["customer"])["currencies"] == []
    odd = api.ok("post", "/customers", {"code": "C9", "name": "Silva & <b>Filhos"}, 201)
    assert api.get(f"/accounts/statement.pdf?party_id={odd['id']}").status_code == 200
    headers = {**login(client, org_b["admin_email"]), "X-Company-Id": org_b["company_id"]}
    assert client.get(f"/api/v1/accounts/statement?party_id={odd['id']}", headers=headers).status_code == 404
