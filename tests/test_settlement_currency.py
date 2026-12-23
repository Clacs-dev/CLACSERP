"""Liquidações, contas e transferências não misturam moedas."""

from decimal import Decimal

from app.core.clock import today
from app.models import OpenItem, Settlement, TreasuryTransfer
from tests.test_accounts import api, base  # noqa: F401 — fixtures partilhadas

D = Decimal


def _code(r, status, code):
    assert r.status_code == status and r.json()["error"]["code"] == code, r.text


def _account(api, code, currency, opening="1000"):  # noqa: F811
    return api.ok("post", "/treasury/accounts", {"code": code, "name": code, "account_type": "bank",
                                                 "currency": currency, "opening_balance": opening}, 201)


def _balance(api, account):  # noqa: F811
    return D(api.ok("get", f"/treasury/accounts/{account['id']}")["current_balance"])


def _item(session_factory, org, party_id, kind="receivable", currency="USD"):
    with session_factory() as db:
        item = OpenItem(tenant_id=org["tenant_id"], company_id=org["company_id"], kind=kind, party_id=party_id,
                        party_type="customer" if kind == "receivable" else "supplier", currency=currency,
                        source_doc_type="FT", source_doc_id=f"x-{kind}", source_doc_number="FT X/1",
                        issue_date=today(), original_amount=D("100"))
        db.add(item)
        db.commit()
        return item.id


def _settled(session_factory, item_id):
    with session_factory() as db:
        return db.get(OpenItem, item_id).settled_amount


def test_receipt_must_match_document_currency(api, base, org_a, session_factory):  # noqa: F811
    item = _item(session_factory, org_a, base["customer"]["id"])
    body = {"party_id": base["customer"]["id"], "amount": "100", "allocations": [{"open_item_id": item, "amount": "100"}]}
    _code(api.post("/accounts/receipts", body), 422, "accounts.currency_mismatch")  # sem moeda = moeda base
    assert _settled(session_factory, item) == 0

    advance = api.ok("post", "/accounts/receipts", {"party_id": base["customer"]["id"], "amount": "100"}, 201)
    _code(api.post(f"/accounts/settlements/{advance['id']}/allocate", {"allocations": body["allocations"]}),
          422, "accounts.currency_mismatch")

    ok = api.ok("post", "/accounts/receipts", {**body, "currency": "usd", "exchange_rate": "900"}, 201)
    assert ok["currency"] == "USD" and _settled(session_factory, item) == 100


def test_account_must_match_settlement_currency(api, base):  # noqa: F811
    usd = _account(api, "BUSD", "usd")
    assert usd["currency"] == "USD"
    body = {"party_id": base["customer"]["id"], "amount": "100", "account_id": usd["id"]}
    _code(api.post("/accounts/receipts", body), 422, "treasury.currency_mismatch")
    assert _balance(api, usd) == 1000
    receipt = api.ok("post", "/accounts/receipts", {**body, "currency": "USD", "exchange_rate": "900"}, 201)
    assert _balance(api, usd) == 1100
    api.ok("post", f"/accounts/settlements/{receipt['id']}/reverse", {"reason": "Engano"})
    assert _balance(api, usd) == 1000


def test_pending_payment_is_checked_on_submit_and_on_approval(api, base, org_a, session_factory):  # noqa: F811
    api.ok("patch", "/companies/current", {"payment_approval_limit": "10"})
    supplier = base["supplier"]["id"]
    usd, aoa = _account(api, "BUSD", "USD"), _account(api, "BAOA", "AOA")
    item = _item(session_factory, org_a, supplier, "payable", "AOA")
    body = {"party_id": supplier, "amount": "100", "allocations": [{"open_item_id": item, "amount": "100"}]}
    _code(api.post("/accounts/payments", {**body, "account_id": usd["id"]}), 422, "treasury.currency_mismatch")
    pending = api.ok("post", "/accounts/payments", {**body, "account_id": aoa["id"]}, 201)
    assert pending["status"] == "pending_approval"

    # pagamentos submetidos antes desta regra: a aprovação volta a verificar
    with session_factory() as db:
        s = db.get(Settlement, pending["id"])
        s.currency, s.submitted_by = "USD", None
        db.commit()
    _code(api.post(f"/accounts/payments/{pending['id']}/approve"), 422, "accounts.currency_mismatch")
    with session_factory() as db:
        db.get(OpenItem, item).currency = "USD"
        db.commit()
    _code(api.post(f"/accounts/payments/{pending['id']}/approve"), 422, "treasury.currency_mismatch")
    assert _settled(session_factory, item) == 0 and _balance(api, aoa) == 1000


def test_transfer_needs_same_currency(api, session_factory):  # noqa: F811
    usd, aoa, usd2 = _account(api, "BUSD", "USD"), _account(api, "BAOA", "AOA"), _account(api, "BUSD2", "USD")
    body = {"source_account_id": usd["id"], "dest_account_id": aoa["id"], "amount": "50"}
    _code(api.post("/treasury/transfers", body), 422, "treasury.currency_mismatch")
    draft = api.ok("post", "/treasury/transfers", {**body, "dest_account_id": usd2["id"]}, 201)
    with session_factory() as db:  # rascunho anterior a esta regra
        db.get(TreasuryTransfer, draft["id"]).dest_account_id = aoa["id"]
        db.commit()
    _code(api.post(f"/treasury/transfers/{draft['id']}/execute"), 422, "treasury.currency_mismatch")
    assert _balance(api, usd) == _balance(api, aoa) == 1000


def test_account_currency_is_locked_after_movements(api, base, client):  # noqa: F811
    usd = _account(api, "BUSD", "USD")
    url, data = f"/api/v1/treasury/accounts/{usd['id']}", {"code": "BUSD", "name": "Novo nome", "account_type": "bank"}

    def edit(**extra):
        return client.patch(url, json={**data, **extra}, headers=api.h)

    assert edit().json()["currency"] == "USD"  # omitir não repõe AOA
    assert edit(currency="eur").json()["currency"] == "EUR"  # ainda sem movimentos
    api.ok("post", "/accounts/receipts", {"party_id": base["customer"]["id"], "amount": "5", "currency": "EUR", "exchange_rate": "1000",
                                          "account_id": usd["id"]}, 201)
    _code(edit(currency="AOA"), 409, "treasury.currency_locked")
    assert edit(currency="EUR").status_code == 200
