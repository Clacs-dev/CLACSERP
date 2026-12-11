from app.core.clock import today
from tests.conftest import login

YEAR = today().year


def _ctx(client, org):
    h = login(client, org["admin_email"])
    return {**h, "X-Company-Id": org["company_id"]}


def _new_series(client, ch, code, is_default=False):
    r = client.post("/api/v1/series", json={
        "doc_type": "FT", "code": code, "fiscal_year": YEAR, "is_default": is_default,
    }, headers=ch)
    assert r.status_code == 201, r.text
    return r.json()


def test_patch_description_and_promote_default(client, org_a):
    ch = _ctx(client, org_a)
    a = _new_series(client, ch, "A", is_default=True)
    b = _new_series(client, ch, "B")
    assert a["is_default"] and not b["is_default"]

    r = client.patch(f"/api/v1/series/{b['id']}",
                     json={"description": "Série caixa", "is_default": True}, headers=ch)
    assert r.status_code == 200, r.text
    assert r.json()["description"] == "Série caixa" and r.json()["is_default"] is True

    # A deixou de ser a série por defeito
    series = {s["id"]: s for s in client.get("/api/v1/series", headers=ch).json()}
    assert series[a["id"]]["is_default"] is False


def test_next_number_only_advances(client, org_a):
    ch = _ctx(client, org_a)
    s = _new_series(client, ch, "A")
    assert s["next_number"] == 1

    up = client.patch(f"/api/v1/series/{s['id']}", json={"next_number": 100}, headers=ch)
    assert up.status_code == 200 and up.json()["next_number"] == 100

    down = client.patch(f"/api/v1/series/{s['id']}", json={"next_number": 50}, headers=ch)
    assert down.status_code == 409 and down.json()["error"]["code"] == "series.next_number"


def test_cannot_patch_closed_series(client, org_a):
    ch = _ctx(client, org_a)
    s = _new_series(client, ch, "A")
    assert client.post(f"/api/v1/series/{s['id']}/close", headers=ch).status_code == 200
    r = client.patch(f"/api/v1/series/{s['id']}", json={"description": "x"}, headers=ch)
    assert r.status_code == 409 and r.json()["error"]["code"] == "series.closed"


def test_patch_series_not_found(client, org_a):
    ch = _ctx(client, org_a)
    r = client.patch("/api/v1/series/nao-existe", json={"description": "x"}, headers=ch)
    assert r.status_code == 404
