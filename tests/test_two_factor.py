"""Autenticação em dois passos: activar, entrar, recuperar, obrigar a organização."""

import pytest

from app.models import IdempotencyKey, UserTwoFactor
from app.services import two_factor
from tests.conftest import PASSWORD, login

AUTH = "/api/v1/auth"


@pytest.fixture()
def clock(monkeypatch):
    """Relógio controlado: cada código só serve uma vez, por isso os testes avançam o tempo."""
    state = {"step": 60_000_000}
    monkeypatch.setattr(two_factor, "current_step", lambda: state["step"])
    return state


def _enter(client, org, password=PASSWORD):
    r = client.post(f"{AUTH}/token", data={"username": org["admin_email"], "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _enable(client, clock, org):
    h = login(client, org["admin_email"])
    setup = client.post(f"{AUTH}/2fa/setup", json={"password": PASSWORD}, headers=h).json()
    r = client.post(f"{AUTH}/2fa/confirm", json={"code": two_factor.code_at(setup["secret"], clock["step"])}, headers=h)
    assert r.status_code == 200, r.text
    clock["step"] += 1
    return setup["secret"], r.json()


def _verify(client, pending, code):
    return client.post(f"{AUTH}/2fa/verify", json={"two_factor_token": pending["two_factor_token"], "code": code})


def test_codes_match_the_standard():
    """Valores de referência do RFC 6238 (SHA-1), com os 6 últimos algarismos."""
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    for seconds, code in ((59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130")):
        assert two_factor.code_at(secret, seconds // 30) == code


def test_login_without_two_factor_does_not_change(client, org_a):
    body = _enter(client, org_a)
    assert body["access_token"] and "two_factor_token" not in body
    me = client.get(f"{AUTH}/me", headers=_bearer(body["access_token"])).json()
    assert me["two_factor_enabled"] is False


def test_setup_needs_password_and_changes_nothing_until_confirmed(client, clock, org_a):
    h = login(client, org_a["admin_email"])
    assert client.post(f"{AUTH}/2fa/setup", json={}, headers=h).status_code == 401
    assert client.post(f"{AUTH}/2fa/setup", json={"password": "errada"}, headers=h).status_code == 401
    out = client.post(f"{AUTH}/2fa/setup", json={"password": PASSWORD}, headers=h).json()
    assert out["otpauth_uri"].startswith("otpauth://totp/CLACS%20ERP:") and "<svg" in out["qr_svg"]
    assert client.post(f"{AUTH}/2fa/confirm", json={"code": "000000"}, headers=h).status_code == 401
    assert "access_token" in _enter(client, org_a)


def test_login_in_two_steps(client, clock, org_a, session_factory):
    secret, confirmed = _enable(client, clock, org_a)
    assert len(set(confirmed["recovery_codes"])) == 10
    with session_factory() as db:
        assert secret not in db.query(UserTwoFactor).one().secret  # guardado cifrado
    pending = _enter(client, org_a)
    assert pending["two_factor_required"] and "access_token" not in pending
    # O token intermédio não abre a API nem se renova
    assert client.get(f"{AUTH}/me", headers=_bearer(pending["two_factor_token"])).status_code == 401
    assert client.post(f"{AUTH}/refresh", json={"refresh_token": pending["two_factor_token"]}).status_code == 401
    assert client.post(f"{AUTH}/2fa/setup", json={}, headers=_bearer(pending["two_factor_token"])).status_code == 401
    code = two_factor.code_at(secret, clock["step"])
    ok = _verify(client, pending, code)
    assert ok.status_code == 200
    assert client.get(f"{AUTH}/me", headers=_bearer(ok.json()["access_token"])).json()["two_factor_enabled"]
    assert client.post(f"{AUTH}/refresh", json={"refresh_token": ok.json()["refresh_token"]}).status_code == 200
    # O mesmo código não serve segunda vez, nem um anterior
    assert _verify(client, _enter(client, org_a), code).status_code == 401
    assert _verify(client, _enter(client, org_a), two_factor.code_at(secret, clock["step"] - 1)).status_code == 401
    # Relógio do telemóvel 30 s adiantado: aceita
    assert _verify(client, _enter(client, org_a), two_factor.code_at(secret, clock["step"] + 1)).status_code == 200


def test_sessions_opened_before_do_not_renew(client, clock, org_a):
    old = _enter(client, org_a)
    _, confirmed = _enable(client, clock, org_a)
    r = client.post(f"{AUTH}/refresh", json={"refresh_token": old["refresh_token"]})
    assert r.status_code == 401 and r.json()["error"]["code"] == "auth.two_factor_required"
    assert client.post(f"{AUTH}/refresh", json={"refresh_token": confirmed["refresh_token"]}).status_code == 200


def test_five_wrong_codes_lock_even_the_right_one(client, clock, org_a, session_factory):
    from datetime import timedelta

    secret, confirmed = _enable(client, clock, org_a)
    pending = _enter(client, org_a)
    for _ in range(5):
        assert _verify(client, pending, "000000").status_code == 401
    right = two_factor.code_at(secret, clock["step"])
    assert _verify(client, pending, right).status_code == 429
    assert _verify(client, pending, confirmed["recovery_codes"][0]).status_code == 429
    with session_factory() as db:
        row = db.query(UserTwoFactor).one()
        row.last_attempt_at -= timedelta(minutes=16)
        db.commit()
    assert _verify(client, pending, right).status_code == 200


def test_recovery_code_works_once_and_can_be_renewed(client, clock, org_a):
    secret, confirmed = _enable(client, clock, org_a)
    code = confirmed["recovery_codes"][0]
    ok = _verify(client, _enter(client, org_a), code.lower().replace("-", " "))
    assert ok.status_code == 200
    h = _bearer(ok.json()["access_token"])
    assert client.get(f"{AUTH}/2fa", headers=h).json()["recovery_codes_left"] == 9
    assert _verify(client, _enter(client, org_a), code).status_code == 401
    new = client.post(f"{AUTH}/2fa/recovery-codes", json={"code": two_factor.code_at(secret, clock["step"])}, headers=h).json()
    assert _verify(client, _enter(client, org_a), confirmed["recovery_codes"][1]).status_code == 401
    assert _verify(client, _enter(client, org_a), new["recovery_codes"][0]).status_code == 200


def test_disable_needs_password_and_code(client, clock, org_a):
    secret, confirmed = _enable(client, clock, org_a)
    h, code = _bearer(confirmed["access_token"]), two_factor.code_at(secret, clock["step"])
    assert client.post(f"{AUTH}/2fa/setup", json={"password": PASSWORD}, headers=h).status_code == 409
    assert client.post(f"{AUTH}/2fa/disable", json={"password": "errada", "code": code}, headers=h).status_code == 401
    assert client.post(f"{AUTH}/2fa/disable", json={"password": PASSWORD, "code": "000000"}, headers=h).status_code == 401
    assert client.post(f"{AUTH}/2fa/disable", json={"password": PASSWORD, "code": code}, headers=h).status_code == 200
    assert "access_token" in _enter(client, org_a)


def _user(client, h, email="ana@orga.example.com"):
    r = client.post("/api/v1/users", json={"email": email, "full_name": "Ana", "password": PASSWORD}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_organization_can_require_it(client, clock, org_a):
    h = login(client, org_a["admin_email"])
    _user(client, h)
    ana = {"admin_email": "ana@orga.example.com"}
    old = _enter(client, ana)
    url = "/api/v1/organization/security"
    # Quem obriga os outros tem de o ter: senão ficava de fora
    assert client.put(url, json={"require_two_factor": True}, headers=h).status_code == 409
    secret, confirmed = _enable(client, clock, org_a)
    h = _bearer(confirmed["access_token"])
    out = client.put(url, json={"require_two_factor": True}, headers=h).json()
    assert [u["email"] for u in out["users_without_two_factor"]] == ["ana@orga.example.com"]
    assert client.get(url, headers=_bearer(old["access_token"])).status_code == 403
    assert client.post(f"{AUTH}/2fa/disable", json={
        "password": PASSWORD, "code": two_factor.code_at(secret, clock["step"])}, headers=h).status_code == 409

    # A Ana já não renova a sessão antiga e só entra depois de activar
    assert client.post(f"{AUTH}/refresh", json={"refresh_token": old["refresh_token"]}).status_code == 401
    pending = _enter(client, ana)
    assert pending["two_factor_setup_required"] and "access_token" not in pending
    t = _bearer(pending["two_factor_token"])
    assert client.get(f"{AUTH}/me", headers=t).status_code == 401
    assert _verify(client, pending, "123456").status_code == 401
    key = client.post(f"{AUTH}/2fa/setup", json={}, headers=t).json()["secret"]
    done = client.post(f"{AUTH}/2fa/confirm", json={"code": two_factor.code_at(key, clock["step"])}, headers=t).json()
    assert client.get(f"{AUTH}/me", headers=_bearer(done["access_token"])).status_code == 200


def test_invited_user_cannot_skip_the_rule(client, clock, org_a):
    _, confirmed = _enable(client, clock, org_a)
    h = _bearer(confirmed["access_token"])
    client.put("/api/v1/organization/security", json={"require_two_factor": True}, headers=h)
    invite = client.post("/api/v1/users/invite", json={"email": "rui@orga.example.com", "full_name": "Rui"}, headers=h).json()
    out = client.post(f"{AUTH}/accept-invite", json={"token": invite["invite_token"], "password": PASSWORD}).json()
    assert out["two_factor_setup_required"] and "access_token" not in out


def test_admin_resets_a_lost_phone_only_in_own_organization(client, clock, org_a, org_b):
    h = login(client, org_a["admin_email"])
    uid = _user(client, h)
    _enable(client, clock, {"admin_email": "ana@orga.example.com"})
    other = login(client, org_b["admin_email"])
    assert client.post(f"/api/v1/users/{uid}/2fa/reset", headers=other).status_code == 404
    assert client.post(f"/api/v1/users/{uid}/2fa/reset", headers=h).status_code == 200
    assert "access_token" in _enter(client, {"admin_email": "ana@orga.example.com"})
    me = client.get(f"{AUTH}/me", headers=h).json()["id"]
    assert client.post(f"/api/v1/users/{me}/2fa/reset", headers=h).status_code == 409


def test_secrets_are_never_kept_for_replay(client, clock, org_a, session_factory):
    h = {**login(client, org_a["admin_email"]), "Idempotency-Key": "abc"}
    assert client.post(f"{AUTH}/2fa/setup", json={"password": PASSWORD}, headers=h).status_code == 200
    with session_factory() as db:
        assert db.query(IdempotencyKey).count() == 0
