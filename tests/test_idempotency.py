import pytest

from tests.conftest import login


@pytest.fixture()
def headers(client, org_a):
    return {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]}


def test_idempotency_key_replays_response(client, headers):
    body = {"code": "C100", "name": "Cliente Idem"}
    h = {**headers, "Idempotency-Key": "abc-123"}
    r1 = client.post("/api/v1/customers", json=body, headers=h)
    assert r1.status_code == 201
    r2 = client.post("/api/v1/customers", json=body, headers=h)
    assert r2.status_code == 201
    assert r2.headers.get("x-idempotent-replay") == "true"
    assert r2.json()["id"] == r1.json()["id"]            # mesma resposta, não criou outro
    assert client.get("/api/v1/customers?q=Idem", headers=headers).json()["total"] == 1


def test_without_key_second_call_is_not_replayed(client, headers):
    body = {"code": "C200", "name": "Cliente Sem Chave"}
    assert client.post("/api/v1/customers", json=body, headers=headers).status_code == 201
    # sem Idempotency-Key, repetir tenta criar de novo e choca com o código único
    assert client.post("/api/v1/customers", json=body, headers=headers).status_code == 409
