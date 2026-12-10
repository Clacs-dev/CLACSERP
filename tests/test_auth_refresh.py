import pytest

from tests.conftest import PASSWORD


@pytest.fixture()
def creds(org_a):
    return {"username": org_a["admin_email"], "password": PASSWORD}


def _login(client, creds):
    r = client.post("/api/v1/auth/token", data=creds)
    assert r.status_code == 200, r.text
    return r.json()


def test_login_returns_access_and_refresh(client, creds):
    body = _login(client, creds)
    assert body["access_token"] and body["refresh_token"]
    assert body["expires_in"] > 0 and body["refresh_expires_in"] > body["expires_in"]


def test_refresh_returns_working_access_token(client, creds):
    body = _login(client, creds)
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": body["refresh_token"]})
    assert r.status_code == 200, r.text
    new = r.json()
    assert new["access_token"] and new["refresh_token"]  # rotação
    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {new['access_token']}"})
    assert me.status_code == 200 and me.json()["email"] == creds["username"]


def test_refresh_token_cannot_be_used_as_bearer(client, creds):
    body = _login(client, creds)
    r = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {body['refresh_token']}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "auth.invalid_token"


def test_access_token_rejected_at_refresh(client, creds):
    body = _login(client, creds)
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": body["access_token"]})
    assert r.status_code == 401 and r.json()["error"]["code"] == "auth.invalid_token"


def test_invalid_refresh_token_rejected(client):
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": "lixo.nao.e.jwt"})
    assert r.status_code == 401
