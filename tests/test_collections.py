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

    def ok(self, method, u, j=None, code=None):
        r = self.get(u) if method == "get" else self.post(u, j)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


def _seed_open_items(session_factory, org_a):
    """Documentos a receber: CUST1 com 1500 vencido (+200 por vencer), CUST2 com 300 vencido."""
    t, c = org_a["tenant_id"], org_a["company_id"]
    rows = [
        ("CUST1", "Cliente Um", 60, D("1000")),
        ("CUST1", "Cliente Um", 100, D("500")),
        ("CUST1", "Cliente Um", -10, D("200")),   # ainda não vencido
        ("CUST2", "Cliente Dois", 5, D("300")),
    ]
    with session_factory() as db:
        for i, (pid, name, days_overdue, amount) in enumerate(rows):
            db.add(OpenItem(
                tenant_id=t, company_id=c, kind="receivable", party_type="customer", party_id=pid, party_name=name,
                source_doc_type="FT", source_doc_id=f"doc-{i}", source_doc_number=f"FT/{i}",
                issue_date=today() - timedelta(days=days_overdue + 30),
                due_date=today() - timedelta(days=days_overdue), original_amount=amount, status="open",
            ))
        db.commit()


def test_aging_buckets(api, session_factory, org_a):
    _seed_open_items(session_factory, org_a)
    rows = {r["party_id"]: r for r in api.ok("get", "/accounts/aging")}
    c1 = rows["CUST1"]
    assert D(c1["total"]) == D("1700") and D(c1["overdue"]) == D("1500")
    assert D(c1["buckets"]["d_31_60"]) == D("1000") and D(c1["buckets"]["d_90_plus"]) == D("500")
    assert D(c1["buckets"]["not_due"]) == D("200") and c1["max_days"] == 100 and c1["overdue_count"] == 2
    assert D(rows["CUST2"]["buckets"]["d_1_30"]) == D("300")


def test_generate_reminders_dedup_and_send(api, session_factory, org_a):
    _seed_open_items(session_factory, org_a)
    created = api.ok("post", "/accounts/reminders/generate", {"min_days": 1}, 201)
    by_cust = {r["customer_id"]: r for r in created}
    assert set(by_cust) == {"CUST1", "CUST2"}
    assert D(by_cust["CUST1"]["amount_overdue"]) == D("1500") and by_cust["CUST1"]["level"] == 3
    assert by_cust["CUST2"]["level"] == 1

    # gerar de novo (mesma data) não duplica os que estão em rascunho
    assert api.ok("post", "/accounts/reminders/generate", {"min_days": 1}, 201) == []

    # marcar enviado
    sent = api.ok("post", f"/accounts/reminders/{by_cust['CUST1']['id']}/sent")
    assert sent["status"] == "sent"
    drafts = api.ok("get", "/accounts/reminders?status=draft")["items"]
    assert {r["customer_id"] for r in drafts} == {"CUST2"}


def test_generate_reminders_respects_min_days(api, session_factory, org_a):
    _seed_open_items(session_factory, org_a)
    # min_days alto: só CUST1 (máx 100 dias) qualifica; CUST2 (5 dias) fica de fora
    created = api.ok("post", "/accounts/reminders/generate", {"min_days": 30}, 201)
    assert {r["customer_id"] for r in created} == {"CUST1"}
