"""O número dos documentos é sempre atribuído pelo servidor, sem configurar séries antes."""

from datetime import date

import pytest

from app.core.clock import today
from app.models import DocumentSeries, SalesDocument
from tests.test_accounts import YEAR, Api, login  # noqa: F401

LINE = {"quantity": "2", "unit_price": "1000"}


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


@pytest.fixture()
def base(api):
    """Empresa sem nenhuma série criada à mão."""
    tax = next(t["id"] for t in api.ok("get", "/tax-codes") if t["code"] == "IVA14")
    unit = next(u["id"] for u in api.ok("get", "/units") if u["code"] == "UN")
    item = api.ok("post", "/items", {"code": "A1", "description": "Cadeira", "unit_id": unit, "tax_code_id": tax,
                                     "sale_price": "1000"}, 201)["id"]
    customer = api.ok("post", "/customers", {"code": "C1", "name": "Cliente", "nif": "5417000000"}, 201)["id"]
    warehouse = next(w["id"] for w in api.ok("get", "/inventory/warehouses") if w["code"] == "PRINCIPAL")
    return {"item": item, "customer": customer, "warehouse": warehouse}


def _draft(api, base, doc_type, **extra):
    return api.ok("post", "/sales/documents", {"doc_type": doc_type, "customer_id": base["customer"], "reason": "Teste",
                                               "lines": [{"item_id": base["item"], **LINE}], **extra}, 201)


def _issue(api, doc):
    return api.ok("post", f"/sales/documents/{doc['id']}/issue")


def _stock_in(api, base):
    mov = api.ok("post", "/inventory/movements", {"movement_type": "in", "warehouse_id": base["warehouse"], "lines": [
        {"item_id": base["item"], "quantity": "50", "unit_cost": "600"}]}, 201)
    return api.ok("post", f"/inventory/movements/{mov['id']}/confirm")


@pytest.mark.parametrize("doc_type", ["PP", "ECL", "GR", "FT", "FR", "ND"])
def test_sales_documents_number_themselves(api, base, doc_type):
    assert _stock_in(api, base)["doc_number"] == f"MOV A{YEAR}/1"
    drafts = [_draft(api, base, doc_type) for _ in range(3)]
    assert all(d["number"] is None for d in drafts)  # um rascunho apagado não pode deixar buracos
    assert [_issue(api, d)["doc_number"] for d in drafts] == [f"{doc_type} A{YEAR}/{n}" for n in (1, 2, 3)]


def test_credit_note_numbers_itself(api, base):
    ft = _issue(api, _draft(api, base, "FT"))
    nc = api.ok("post", f"/sales/documents/{ft['id']}/convert", {"target_type": "NC", "reason": "Engano"}, 201)
    assert _issue(api, nc)["doc_number"] == f"NC A{YEAR}/1"


def test_requisition_is_numbered_on_submit(api, base):
    body = {"department": "TI", "requester": "Ana", "lines": [{"item_id": base["item"], "quantity": "1"}]}
    for n in (1, 2):
        req = api.ok("post", "/purchasing/requisitions", body, 201)
        assert req["doc_number"] is None
        assert api.ok("post", f"/purchasing/requisitions/{req['id']}/submit")["doc_number"] == f"REQ A{YEAR}/{n}"


def test_default_series_wins_and_closed_series_are_not_reopened(api, base):
    a = api.ok("post", "/series", {"doc_type": "FT", "code": "A", "fiscal_year": YEAR}, 201)["id"]
    b = api.ok("post", "/series", {"doc_type": "FT", "code": "B", "fiscal_year": YEAR, "is_default": True}, 201)["id"]
    assert _issue(api, _draft(api, base, "FT"))["doc_number"] == f"FT B{YEAR}/1"
    assert _issue(api, _draft(api, base, "FT", series_id=a))["doc_number"] == f"FT A{YEAR}/1"
    for s in (a, b):
        api.ok("post", f"/series/{s}/close")
    r = api.post("/sales/documents", {"doc_type": "FT", "customer_id": base["customer"],
                                      "lines": [{"item_id": base["item"], **LINE}]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "series.all_closed"


def test_draft_keeps_its_series_until_the_year_changes(api, base, client, session_factory):
    a = api.ok("post", "/series", {"doc_type": "PP", "code": "X", "fiscal_year": YEAR}, 201)["id"]
    api.ok("post", "/series", {"doc_type": "PP", "code": "Y", "fiscal_year": YEAR, "is_default": True}, 201)
    doc = _draft(api, base, "PP", series_id=a)
    body = {"doc_type": "PP", "customer_id": base["customer"], "lines": [{"item_id": base["item"], **LINE}]}
    url = f"/api/v1/sales/documents/{doc['id']}"
    assert client.put(url, json=body, headers=api.h).json()["series_id"] == a
    moved = client.put(url, json={**body, "issue_date": f"{YEAR - 1}-12-31"}, headers=api.h).json()
    with session_factory() as db:
        assert db.get(DocumentSeries, moved["series_id"]).fiscal_year == YEAR - 1


def test_duplicating_last_years_document_uses_this_years_series(api, base, session_factory):
    doc = _issue(api, _draft(api, base, "PP"))
    with session_factory() as db:
        db.get(DocumentSeries, doc["series_id"]).fiscal_year = YEAR - 1
        db.get(SalesDocument, doc["id"]).issue_date = date(YEAR - 1, 5, 1)
        db.commit()
    copy = api.ok("post", f"/sales/documents/{doc['id']}/duplicate", None, 201)
    assert copy["issue_date"] == today().isoformat()
    assert _issue(api, copy)["doc_number"] == f"PP A{YEAR}/1"
