"""Propostas (§4.4): estados enviada e expirada, além de aceite/rejeitada."""

from datetime import timedelta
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
    pp = api.ok("post", "/series", {"doc_type": "PP", "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
    return {"customer": customer, "goods": goods, "pp": pp}


def proposal(api, base, valid_until=None):
    body = {"doc_type": "PP", "series_id": base["pp"], "customer_id": base["customer"]["id"],
            "lines": [{"item_id": base["goods"]["id"], "quantity": "1"}]}
    if valid_until:
        body["valid_until"] = valid_until
    return api.ok("post", "/sales/documents", body, 201)


def test_send_then_accept(api, base):
    pp = proposal(api, base, (today() + timedelta(days=7)).isoformat())
    pp = api.ok("post", f"/sales/documents/{pp['id']}/issue")
    assert pp["status"] == "issued"

    sent = api.ok("post", f"/sales/documents/{pp['id']}/send")
    assert sent["status"] == "sent" and sent["sent_at"]
    assert api.ok("post", f"/sales/documents/{pp['id']}/send")["status"] == "sent"  # idempotente

    dec = api.ok("post", f"/sales/documents/{pp['id']}/decision", {"decision": "accepted"})
    assert dec["status"] == "accepted"


def test_send_requires_issued(api, base):
    pp = proposal(api, base)
    r = api.post(f"/sales/documents/{pp['id']}/send")
    assert r.status_code == 409 and r.json()["error"]["code"] == "sales.not_issued"


def test_expired_proposal_blocks_decision(api, base):
    pp = proposal(api, base, (today() - timedelta(days=1)).isoformat())
    api.ok("post", f"/sales/documents/{pp['id']}/issue")
    r = api.post(f"/sales/documents/{pp['id']}/decision", {"decision": "accepted"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "sales.proposal_expired"
    assert api.ok("get", f"/sales/documents/{pp['id']}")["status"] == "issued"  # bloqueio não muda o estado
    # a expiração é explícita e persiste
    assert api.ok("post", f"/sales/documents/{pp['id']}/expire")["status"] == "expired"


def test_expire_endpoint(api, base):
    pp = proposal(api, base, (today() - timedelta(days=1)).isoformat())
    api.ok("post", f"/sales/documents/{pp['id']}/issue")
    assert api.ok("post", f"/sales/documents/{pp['id']}/expire")["status"] == "expired"

    ok = proposal(api, base, (today() + timedelta(days=7)).isoformat())
    api.ok("post", f"/sales/documents/{ok['id']}/issue")
    r = api.post(f"/sales/documents/{ok['id']}/expire")
    assert r.status_code == 409 and r.json()["error"]["code"] == "sales.not_expired"
