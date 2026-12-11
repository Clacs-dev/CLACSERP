from app.core.clock import today
from tests.conftest import login

YEAR = today().year


def _ctx(client, org):
    h = login(client, org["admin_email"])
    return h, {**h, "X-Company-Id": org["company_id"]}


def _book(client, ch):
    acc = {a["code"]: a["id"] for a in client.get("/api/v1/accounting/accounts", headers=ch).json()}
    jrn = {j["code"]: j["id"] for j in client.get("/api/v1/accounting/journals", headers=ch).json()}
    return acc, jrn


def test_edit_company_by_id(client, org_a):
    h, _ = _ctx(client, org_a)
    cid = org_a["company_id"]
    r = client.patch(f"/api/v1/companies/{cid}", json={"legal_name": "Nova Legal SA", "country": "PT"}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["legal_name"] == "Nova Legal SA" and body["country"] == "PT"


def test_suspend_blocks_access_and_reactivate_restores(client, org_a):
    h, ch = _ctx(client, org_a)
    cid = org_a["company_id"]
    assert client.patch(f"/api/v1/companies/{cid}", json={"status": "suspended"}, headers=h).status_code == 200
    r = client.get("/api/v1/accounting/accounts", headers=ch)
    assert r.status_code == 403 and r.json()["error"]["code"] == "company.suspended"
    # reactivar não precisa de contexto de empresa (senão ficava-se trancado de fora)
    assert client.patch(f"/api/v1/companies/{cid}", json={"status": "active"}, headers=h).status_code == 200
    assert client.get("/api/v1/accounting/accounts", headers=ch).status_code == 200


def test_change_fiscal_month_realigns_exercise(client, org_a):
    h, ch = _ctx(client, org_a)
    cid = org_a["company_id"]
    r = client.patch(f"/api/v1/companies/{cid}", json={"fiscal_year_start_month": 4}, headers=h)
    assert r.status_code == 200 and r.json()["fiscal_year_start_month"] == 4
    years = client.get("/api/v1/accounting/fiscal-years", headers=ch).json()
    fy = next(f for f in years if f["code"] == str(YEAR))
    assert fy["start_date"] == f"{YEAR}-04-01" and fy["end_date"] == f"{YEAR + 1}-03-31"
    periods = client.get(f"/api/v1/accounting/fiscal-years/{fy['id']}/periods", headers=ch).json()
    assert len(periods) == 12 and any(p["code"] == f"{YEAR}-04" for p in periods)


def test_change_fiscal_month_blocked_after_movements(client, org_a):
    h, ch = _ctx(client, org_a)
    cid = org_a["company_id"]
    acc, jrn = _book(client, ch)
    e = client.post("/api/v1/accounting/entries", json={"journal_id": jrn["OD"], "description": "T", "lines": [
        {"account_id": acc["12"], "debit": "100"}, {"account_id": acc["71"], "credit": "100"}]}, headers=ch).json()
    assert client.post(f"/api/v1/accounting/entries/{e['id']}/post", headers=ch).status_code == 200
    r = client.patch(f"/api/v1/companies/{cid}", json={"fiscal_year_start_month": 7}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "company.has_movements"
