"""Duplicar documento de venda (§4.5): novo rascunho com as linhas e dados comerciais."""

from decimal import Decimal

import pytest

from app.core.clock import today
from tests.conftest import login

YEAR = today().year
D = Decimal


class Api:
    def __init__(self, client, headers):
        self.c, self.h = client, headers

    def get(self, url):
        return self.c.get(f"/api/v1{url}", headers=self.h)

    def post(self, url, json=None):
        return self.c.post(f"/api/v1{url}", json=json, headers=self.h)

    def ok(self, method, url, json=None, code=None):
        r = self.get(url) if method == "get" else getattr(self, method)(url, json)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


@pytest.fixture()
def base(api):
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um"}, 201)
    goods = api.ok("post", "/items", {"code": "A1", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"}, 201)
    series = {t: api.ok("post", "/series", {"doc_type": t, "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
              for t in ("PP", "FT", "NC")}
    return {"customer": customer, "goods": goods, "series": series}


def test_duplicate_creates_fresh_draft(api, base):
    pp = api.ok("post", "/sales/documents", {"doc_type": "PP", "series_id": base["series"]["PP"],
                "customer_id": base["customer"]["id"], "notes": "Observação",
                "lines": [{"item_id": base["goods"]["id"], "quantity": "3", "unit_price": "1000"}]}, 201)
    api.ok("post", f"/sales/documents/{pp['id']}/issue")  # original emitido

    dup = api.ok("post", f"/sales/documents/{pp['id']}/duplicate", code=201)
    assert dup["id"] != pp["id"]
    assert dup["status"] == "draft"              # rascunho novo
    assert dup["doc_number"] is None and dup["number"] is None
    assert dup["source_document_id"] is None     # sem ligação de conversão
    assert dup["doc_type"] == "PP" and dup["notes"] == "Observação"
    assert len(dup["lines"]) == 1
    assert D(dup["lines"][0]["quantity"]) == 3 and D(dup["lines"][0]["unit_price"]) == 1000
    assert D(dup["total"]) == D(pp["total"])     # totais recalculados iguais


def test_credit_note_cannot_be_duplicated(api, base):
    # NC exige origem; duplicar é recusado
    ft = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": base["series"]["FT"],
                "customer_id": base["customer"]["id"],
                "lines": [{"item_id": base["goods"]["id"], "quantity": "2", "unit_price": "1000"}]}, 201)
    ft = api.ok("post", f"/sales/documents/{ft['id']}/issue")
    nc = api.ok("post", f"/sales/documents/{ft['id']}/convert", {"target_type": "NC", "series_id": base["series"]["NC"],
                "reason": "Devolução total"}, 201)
    r = api.post(f"/sales/documents/{nc['id']}/duplicate")
    assert r.status_code == 422 and r.json()["error"]["code"] == "sales.no_duplicate"
