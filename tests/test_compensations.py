"""Compensação de notas de crédito com facturas do mesmo parceiro."""

from decimal import Decimal

import pytest

from tests.test_accounts import _issue_ft, api, base  # noqa: F401

D = Decimal


@pytest.fixture()
def docs(api, base):  # noqa: F811
    """Factura de 11.400,00 e nota de crédito de 2.280,00 do mesmo cliente."""
    ft = _issue_ft(api, base)
    nc = api.ok("post", f"/sales/documents/{ft['id']}/convert", {
        "target_type": "NC", "reason": "Artigos com defeito",
        "lines": [{"source_line_id": ft["lines"][0]["id"], "quantity": "2"}]}, 201)
    api.ok("post", f"/sales/documents/{nc['id']}/issue")
    items = {i["source_doc_type"]: i for i in _items(api)}
    return {"ft": ft, "customer": base["customer"]["id"], "items": items}


def _items(api):  # noqa: F811
    return api.ok("get", "/accounts/open-items?kind=receivable&only_open=false")["items"]


def _body(docs, ft="2280", nc="2280", **extra):
    return {"party_id": docs["customer"], "documents": [
        {"open_item_id": docs["items"]["FT"]["id"], "amount": ft},
        {"open_item_id": docs["items"]["NC"]["id"], "amount": nc}], **extra}


def _state(api):  # noqa: F811
    return {i["source_doc_type"]: (D(i["balance"]), i["status"]) for i in _items(api)}


def test_credit_note_settles_part_of_the_invoice(api, docs):  # noqa: F811
    before = api.ok("get", "/accounts/balances")[0]["balance"]
    comp = api.ok("post", "/accounts/compensations", _body(docs), 201)
    assert comp["doc_number"].startswith("CMP") and D(comp["amount"]) == D("2280")
    assert sum(D(ln["amount"]) for ln in comp["lines"]) == 0
    assert _state(api) == {"FT": (D("9120"), "partially_settled"), "NC": (D(0), "settled")}
    assert api.ok("get", f"/sales/documents/{docs['ft']['id']}")["status"] == "partially_liquidated"
    assert api.ok("get", "/accounts/balances")[0]["balance"] == before  # o cliente deve o mesmo

    # o resto recebe-se em dinheiro e a factura fica liquidada
    api.ok("post", "/accounts/receipts", {"party_id": docs["customer"], "amount": "9120", "allocations": [
        {"open_item_id": docs["items"]["FT"]["id"], "amount": "9120"}]}, 201)
    assert api.ok("get", f"/sales/documents/{docs['ft']['id']}")["status"] == "liquidated"


def test_reversal_reopens_both(api, docs):  # noqa: F811
    comp = api.ok("post", "/accounts/compensations", _body(docs, "1000", "1000"), 201)
    assert _state(api)["NC"] == (D("-1280"), "partially_settled")
    undone = api.ok("post", f"/accounts/compensations/{comp['id']}/reverse", {"reason": "Factura errada"})
    assert undone["status"] == "reversed"
    assert _state(api) == {"FT": (D("11400"), "open"), "NC": (D("-2280"), "open")}
    api.ok("post", f"/accounts/compensations/{comp['id']}/reverse", {"reason": "Outra vez"})  # não desfaz duas vezes
    assert _state(api)["FT"][0] == D("11400")
    assert api.ok("get", f"/sales/documents/{docs['ft']['id']}")["status"] == "issued"


def test_invalid_compensations(api, docs):  # noqa: F811
    def code(body):
        r = api.post("/accounts/compensations", body)
        return r.status_code, r.json()["error"]["code"]

    assert code(_body(docs, "2000", "2280")) == (422, "accounts.compensation_unbalanced")
    assert code(_body(docs, "3000", "3000")) == (409, "accounts.over_allocation")
    assert code(_body(docs, compensation_date="2020-01-01")) == (422, "accounts.compensation_date")
    ft = {"open_item_id": docs["items"]["FT"]["id"], "amount": "100"}
    assert code({"party_id": docs["customer"], "documents": [ft, ft]}) == (422, "accounts.duplicate_document")
    other = api.ok("post", "/customers", {"code": "C002", "name": "Cliente Dois"}, 201)
    assert code({**_body(docs), "party_id": other["id"]}) == (422, "accounts.wrong_party")
    assert code({**_body(docs), "kind": "payable"})[0] == 422
    assert _state(api) == {"FT": (D("11400"), "open"), "NC": (D("-2280"), "open")}
