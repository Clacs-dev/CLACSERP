from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.clock import today
from app.models import OpenItem
from tests.conftest import login

D = Decimal


class Api:
    def __init__(self, client, headers):
        self.c, self.h = client, headers

    def get(self, u):
        return self.c.get(f"/api/v1{u}", headers=self.h)

    def post(self, u, j=None):
        return self.c.post(f"/api/v1{u}", json=j, headers=self.h)

    def delete(self, u):
        return self.c.delete(f"/api/v1{u}", headers=self.h)

    def ok(self, method, u, j=None, code=None):
        if method == "get":
            r = self.get(u)
        elif method == "post":
            r = self.post(u, j)
        else:
            r = self.delete(u)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json() if r.content else None


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


def test_set_list_and_update_rate(api):
    created = api.ok("post", "/exchange-rates", {"currency": "usd", "rate": "900.5", "source": "BNA"}, 201)
    assert created["currency"] == "USD" and created["base_currency"] == "AOA"
    assert D(created["rate"]) == D("900.5")

    # mesma moeda e data → atualiza (não duplica)
    api.ok("post", "/exchange-rates", {"currency": "USD", "rate": "905", "rate_date": today().isoformat()}, 201)
    rows = api.ok("get", "/exchange-rates?currency=USD")["items"]
    assert len(rows) == 1 and D(rows[0]["rate"]) == D("905")


def test_convert_uses_rate_and_base_is_identity(api):
    api.ok("post", "/exchange-rates", {"currency": "USD", "rate": "900"}, 201)
    conv = api.ok("get", f"/exchange-rates/convert?amount=100&currency=USD&on={today().isoformat()}")
    assert D(conv["amount_base"]) == D("900") * 100 and conv["base_currency"] == "AOA"
    # moeda base converte 1:1
    base = api.ok("get", "/exchange-rates/convert?amount=50&currency=AOA")
    assert D(base["rate"]) == D("1") and D(base["amount_base"]) == D("50")


def test_set_rate_rejects_base_and_nonpositive(api):
    assert api.post("/exchange-rates", {"currency": "AOA", "rate": "1"}).status_code == 422
    assert api.post("/exchange-rates", {"currency": "USD", "rate": "0"}).status_code == 422


def test_convert_without_rate_is_422(api):
    assert api.get("/exchange-rates/convert?amount=10&currency=EUR").status_code == 422


def test_delete_rate(api):
    created = api.ok("post", "/exchange-rates", {"currency": "USD", "rate": "900"}, 201)
    api.ok("delete", f"/exchange-rates/{created['id']}", code=204)
    assert api.ok("get", "/exchange-rates")["items"] == []


def _seed(session_factory, org_a, currency, amount, issue_days_ago=40, due_days_ago=10):
    t, c = org_a["tenant_id"], org_a["company_id"]
    with session_factory() as db:
        db.add(OpenItem(
            tenant_id=t, company_id=c, kind="receivable", party_type="customer",
            party_id=f"CUST-{currency}", party_name=f"Cliente {currency}",
            source_doc_type="FT", source_doc_id=f"doc-{currency}", source_doc_number=f"FT/{currency}",
            issue_date=today() - timedelta(days=issue_days_ago),
            due_date=today() - timedelta(days=due_days_ago),
            currency=currency, original_amount=D(amount), status="open",
        ))
        db.commit()


def test_aging_consolidated_in_base(api, session_factory, org_a):
    _seed(session_factory, org_a, "AOA", "1000")
    _seed(session_factory, org_a, "USD", "100")  # 100 USD
    # taxa válida à data do documento (issue_date = hoje-40)
    api.ok("post", "/exchange-rates",
           {"currency": "USD", "rate": "900", "rate_date": (today() - timedelta(days=40)).isoformat()}, 201)

    rows = {r["party_id"]: r for r in api.ok("get", "/accounts/aging?in_base=true")}
    assert D(rows["CUST-USD"]["total"]) == D("90000")  # 100 USD * 900
    assert rows["CUST-USD"]["currency"] == "AOA"
    assert D(rows["CUST-AOA"]["total"]) == D("1000")


def test_aging_in_base_without_rate_is_422(api, session_factory, org_a):
    _seed(session_factory, org_a, "USD", "100")
    assert api.get("/accounts/aging?in_base=true").status_code == 422
    # sem conversão continua a funcionar (comportamento antigo)
    assert api.get("/accounts/aging").status_code == 200
