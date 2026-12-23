"""Estornos de recebimentos, pagamentos, movimentos e transferências (doc. mestre §5.5, §6.5, §13)."""

import xml.etree.ElementTree as ET
from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.clock import today
from app.services import treasury
from tests.conftest import PASSWORD, login
from tests.test_accounting import book  # noqa: F401
from tests.test_accounts import _issue_ft, _receivable, api, base  # noqa: F401 — fixtures partilhadas
from tests.test_concurrency import _conflict, interleave
from tests.test_treasury import Api, _account, _balance

D = Decimal
WHY = {"reason": "Cheque devolvido"}


def _code(response, status, code):
    assert response.status_code == status and response.json()["error"]["code"] == code, response.text


@pytest.fixture()
def paid(api, base):  # noqa: F811
    """Factura de 11400 paga por inteiro para o banco."""
    doc = _issue_ft(api, base)
    bank = _account(api, "BANCO", "bank", "1000")
    item = _receivable(api, base)
    rec = api.ok("post", "/accounts/receipts", {
        "party_id": base["customer"]["id"], "amount": "11400.00", "account_id": bank["id"], "reference": "CHQ 55",
        "allocations": [{"open_item_id": item["id"], "amount": "11400.00"}]}, 201)
    return {"doc": doc, "bank": bank, "rec": rec, "url": f"/accounts/settlements/{rec['id']}/reverse"}


def test_reversing_receipt_restores_everything(api, base, paid):  # noqa: F811
    assert _balance(api, paid["bank"]["id"]) == 12400
    assert api.ok("get", f"/sales/documents/{paid['doc']['id']}")["status"] == "liquidated"
    s = api.ok("post", paid["url"], WHY)
    assert s["status"] == "reversed" and s["doc_number"] == paid["rec"]["doc_number"]
    assert D(s["allocated_amount"]) == D(s["unapplied"]) == 0 and len(s["allocations"]) == 1  # histórico
    assert _balance(api, paid["bank"]["id"]) == 1000
    assert D(_receivable(api, base)["balance"]) == 11400 and _receivable(api, base)["status"] == "open"
    assert api.ok("get", f"/sales/documents/{paid['doc']['id']}")["status"] == "issued"

    movs = api.ok("get", f"/treasury/movements?account_id={paid['bank']['id']}")["items"]
    inverse = next(m for m in movs if m["source_type"] == "reversal")
    original = next(m for m in movs if m["source_type"] == "settlement")
    assert inverse["reverses_id"] == original["id"] and original["reversed_by_id"] == inverse["id"]
    assert original["status"] == "confirmed" and inverse["direction"] == -1

    # repetir não faz nada; e o valor estornado já não se pode aplicar
    api.ok("post", paid["url"], WHY)
    assert _balance(api, paid["bank"]["id"]) == 1000
    body = {"allocations": [{"open_item_id": _receivable(api, base)["id"], "amount": "1"}]}
    _code(api.post(f"/accounts/settlements/{s['id']}/allocate", body), 409, "accounts.settlement_state")
    # a factura pode voltar a ser recebida
    api.ok("post", "/accounts/receipts", {"party_id": base["customer"]["id"], "amount": "11400.00",
           "allocations": [{"open_item_id": _receivable(api, base)["id"], "amount": "11400.00"}]}, 201)
    assert _receivable(api, base) is None


def test_partial_allocation_keeps_other_receipts(api, base):  # noqa: F811
    _issue_ft(api, base)
    item = _receivable(api, base)
    recs = [api.ok("post", "/accounts/receipts", {
        "party_id": base["customer"]["id"], "amount": a, "allocations": [{"open_item_id": item["id"], "amount": a}]}, 201)
        for a in ("4000.00", "7400.00")]
    api.ok("post", f"/accounts/settlements/{recs[1]['id']}/reverse", WHY)
    item = _receivable(api, base)
    assert item["status"] == "partially_settled" and D(item["balance"]) == 7400


def test_reason_and_date_rules(api, paid):  # noqa: F811
    assert api.post(paid["url"], {}).status_code == 422
    assert api.post(paid["url"], {"reason": "   "}).status_code == 422
    for delta in (-1, 1):
        day = (today() + timedelta(days=delta)).isoformat()
        _code(api.post(paid["url"], {**WHY, "reversal_date": day}), 422, "treasury.reversal_date")
    assert _balance(api, paid["bank"]["id"]) == 12400


def test_reversal_needs_its_own_permission(api, client, org_a, paid):  # noqa: F811
    roles = {r["code"]: r["id"] for r in api.ok("get", "/roles")}
    user = api.ok("post", "/users", {"email": "fin@a.example.com", "full_name": "Financeiro", "password": PASSWORD}, 201)
    api.ok("post", f"/users/{user['id']}/assignments", {"company_id": org_a["company_id"], "role_id": roles["finance"]}, 201)
    finance = Api(client, {**login(client, "fin@a.example.com"), "X-Company-Id": org_a["company_id"]})
    assert finance.get("/treasury/accounts").status_code == 200
    assert finance.post(paid["url"], WHY).status_code == 403


def test_cash_already_spent_blocks_reversal(api, base):  # noqa: F811
    cash = _account(api, "CAIXA", "cash")
    rec = api.ok("post", "/accounts/receipts", {"party_id": base["customer"]["id"], "amount": "100", "account_id": cash["id"]}, 201)
    out = api.ok("post", "/treasury/movements", {"account_id": cash["id"], "direction": "out", "amount": "60"}, 201)
    api.ok("post", f"/treasury/movements/{out['id']}/confirm")
    _code(api.post(f"/accounts/settlements/{rec['id']}/reverse", WHY), 409, "treasury.insufficient_funds")
    assert api.ok("get", f"/accounts/settlements/{rec['id']}")["status"] == "confirmed"


def test_two_simultaneous_reversals_count_once(api, paid, monkeypatch):  # noqa: F811
    other = interleave(monkeypatch, treasury, "reverse_settlement_posting", lambda: api.post(paid["url"], WHY))
    _conflict(api.post(paid["url"], WHY))
    assert other[0].status_code == 200 and _balance(api, paid["bank"]["id"]) == 1000


def test_accounting_posts_the_opposite_entry_after_the_original(api, base, book):  # noqa: F811
    supplier = base["supplier"]["id"]
    pay = api.ok("post", "/accounts/payments", {"party_id": supplier, "amount": "250"}, 201)
    rec = api.ok("post", "/accounts/receipts", {"party_id": base["customer"]["id"], "amount": "900"}, 201)
    for s in (pay, rec):
        api.ok("post", f"/accounts/settlements/{s['id']}/reverse", WHY)
    assert api.ok("post", "/accounting/sync")["posted"] == 4
    assert all(D(r["balance"]) == 0 for r in api.ok("get", "/accounting/trial-balance"))
    assert api.ok("post", "/accounting/sync")["posted"] == 0


def test_saft_marks_reversed_receipt(api, paid):  # noqa: F811
    api.ok("post", paid["url"], WHY)
    root = ET.fromstring(api.get(f"/sales/saft?year={today().year}").text)
    find = lambda name: root.findall(f".//{{*}}{name}")  # noqa: E731
    assert [e.text for e in find("PaymentStatus")] == ["A"]
    payments = find("Payments")[0]
    assert payments.find("{*}NumberOfEntries").text == "1" and payments.find("{*}TotalCredit").text == "0.00"


def test_public_validation_warns_about_reversal(api, client, paid, session_factory):  # noqa: F811
    from app.models.archive import DocumentArchive
    with session_factory() as db:
        archive = db.query(DocumentArchive).filter_by(source_id=paid["rec"]["id"]).one()
        token = _share(db, archive)
    assert client.get(f"/api/v1/public/d/{token}/json").json()["estornado"] is False
    api.ok("post", paid["url"], WHY)
    assert client.get(f"/api/v1/public/d/{token}/json").json()["estornado"] is True
    page = client.get(f"/api/v1/public/d/{token}").text
    assert "estornado" in page and "Documento íntegro" not in page


def _share(db, archive):
    from app.models.archive import DocumentShare
    db.add(DocumentShare(tenant_id=archive.tenant_id, company_id=archive.company_id, archive_id=archive.id,
                         token="tok-1", visibility="public"))
    db.commit()
    return "tok-1"


# ---------------------------------------------------------------------------
# Tesouraria
# ---------------------------------------------------------------------------
def test_manual_movement_and_transfer(api):  # noqa: F811
    bank, cash = _account(api, "BANCO", "bank", "1000"), _account(api, "CAIXA", "cash")
    mov = api.ok("post", "/treasury/movements", {"account_id": bank["id"], "direction": "out", "amount": "30"}, 201)
    url = f"/treasury/movements/{mov['id']}/reverse"
    _code(api.post(url, WHY), 409, "treasury.not_confirmed")
    api.ok("post", f"/treasury/movements/{mov['id']}/confirm")
    inverse = api.ok("post", url, WHY, 201)
    assert api.ok("post", url, WHY, 201)["id"] == inverse["id"] and _balance(api, bank["id"]) == 1000
    _code(api.post(f"/treasury/movements/{inverse['id']}/reverse", WHY), 409, "treasury.cannot_reverse")

    for refund, expected in ((True, 1000), (False, 995)):
        t = api.ok("post", "/treasury/transfers", {"source_account_id": bank["id"], "dest_account_id": cash["id"],
                                                   "amount": "200", "fee": "5"}, 201)
        api.ok("post", f"/treasury/transfers/{t['id']}/execute")
        leg = next(m for m in api.ok("get", f"/treasury/movements?account_id={cash['id']}")["items"] if m["source_id"] == t["id"])
        _code(api.post(f"/treasury/movements/{leg['id']}/reverse", WHY), 409, "treasury.cannot_reverse")
        r = api.ok("post", f"/treasury/transfers/{t['id']}/reverse", {**WHY, "refund_fee": refund})
        assert r["status"] == "reversed" and _balance(api, bank["id"]) == expected and _balance(api, cash["id"]) == 0


def test_mistake_and_reversal_are_reconciled_with_each_other(api):  # noqa: F811
    """O banco nunca viu o engano nem o estorno: conferem-se um com o outro, sem linha do extracto."""
    bank = _account(api, "BANCO", "bank", "1000")
    ids = []
    for amount in ("30", "500"):
        mov = api.ok("post", "/treasury/movements", {"account_id": bank["id"], "direction": "in", "amount": amount}, 201)
        api.ok("post", f"/treasury/movements/{mov['id']}/confirm")
        ids.append(mov["id"])
    ids.append(api.ok("post", f"/treasury/movements/{ids[1]}/reverse", WHY, 201)["id"])
    r = api.c.post("/api/v1/treasury/bank-statements", headers=api.h, data={"account_id": bank["id"], "closing_balance": "1030"},
                   files={"file": ("e.csv", f"Data;Valor\n{today().isoformat()};30,00\n".encode())})
    url = f"/treasury/bank-statements/{r.json()['id']}"
    assert len(api.ok("post", f"{url}/auto-match")["outstanding_movements"]) == 2
    _code(api.post(f"{url}/matches", {"movement_ids": [ids[1]]}), 409, "treasury.match_amount")
    st = api.ok("post", f"{url}/matches", {"movement_ids": ids[1:]}, 201)
    assert st["outstanding_movements"] == []
    assert api.ok("post", f"{url}/validate")["status"] == "validated"
    match_id = api.ok("get", f"/treasury/movements/{ids[1]}")["match_id"]
    r = api.c.delete(f"/api/v1{url}/matches/{match_id}", headers=api.h)
    assert r.status_code == 200 and len(r.json()["outstanding_movements"]) == 2
