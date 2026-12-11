from tests.conftest import login

NEW_EMAIL = "convidado@example.com"
NEW_PASS = "Convidado-123"


def _admin(client, org_a):
    return login(client, org_a["admin_email"])


def _invite(client, h, **extra):
    body = {"email": NEW_EMAIL, "full_name": "Convidado Teste", **extra}
    return client.post("/api/v1/users/invite", json=body, headers=h)


def test_invite_creates_invited_user_and_returns_token_in_dev(client, org_a):
    h = _admin(client, org_a)
    r = _invite(client, h)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["user"]["status"] == "invited"
    assert body["email_sent"] is False  # sem SMTP nos testes
    assert body["invite_token"]  # devolvido em desenvolvimento


def test_invited_user_cannot_login_until_accepting(client, org_a):
    h = _admin(client, org_a)
    _invite(client, h)
    r = client.post("/api/v1/auth/token", data={"username": NEW_EMAIL, "password": NEW_PASS})
    assert r.status_code == 401


def test_accept_invite_sets_password_and_activates(client, org_a):
    h = _admin(client, org_a)
    token = _invite(client, h).json()["invite_token"]
    acc = client.post("/api/v1/auth/accept-invite", json={"token": token, "password": NEW_PASS})
    assert acc.status_code == 200 and acc.json()["access_token"]
    # agora já consegue iniciar sessão
    assert client.post("/api/v1/auth/token", data={"username": NEW_EMAIL, "password": NEW_PASS}).status_code == 200


def test_accept_invite_twice_is_409(client, org_a):
    h = _admin(client, org_a)
    token = _invite(client, h).json()["invite_token"]
    client.post("/api/v1/auth/accept-invite", json={"token": token, "password": NEW_PASS})
    again = client.post("/api/v1/auth/accept-invite", json={"token": token, "password": NEW_PASS})
    assert again.status_code == 409 and again.json()["error"]["code"] == "auth.invite_used"


def test_accept_invite_bad_token_is_400(client, org_a):
    r = client.post("/api/v1/auth/accept-invite", json={"token": "lixo", "password": NEW_PASS})
    assert r.status_code == 400 and r.json()["error"]["code"] == "auth.token_invalid"


def test_invite_with_assignment_grants_role(client, org_a):
    h = _admin(client, org_a)
    role = client.get("/api/v1/roles", headers=h).json()[0]
    r = _invite(client, h, assignments=[{"company_id": org_a["company_id"], "role_id": role["id"]}])
    assert r.status_code == 201, r.text
    assignments = r.json()["user"]["assignments"]
    assert len(assignments) == 1 and assignments[0]["role_id"] == role["id"]


def test_forgot_and_reset_password(client, org_a):
    h = _admin(client, org_a)
    token = _invite(client, h).json()["invite_token"]
    client.post("/api/v1/auth/accept-invite", json={"token": token, "password": NEW_PASS})

    fp = client.post("/api/v1/auth/forgot-password", json={"email": NEW_EMAIL})
    assert fp.status_code == 200 and fp.json()["reset_token"]  # token devolvido em dev
    reset = client.post("/api/v1/auth/reset-password",
                        json={"token": fp.json()["reset_token"], "password": "Nova-Senha-9"})
    assert reset.status_code == 200
    # a nova senha funciona, a antiga não
    assert client.post("/api/v1/auth/token", data={"username": NEW_EMAIL, "password": "Nova-Senha-9"}).status_code == 200
    assert client.post("/api/v1/auth/token", data={"username": NEW_EMAIL, "password": NEW_PASS}).status_code == 401


def test_forgot_password_unknown_email_is_generic(client, org_a):
    r = client.post("/api/v1/auth/forgot-password", json={"email": "ninguem@example.com"})
    assert r.status_code == 200 and r.json()["reset_token"] is None
