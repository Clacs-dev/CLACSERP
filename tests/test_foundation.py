from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from app.models import AuditLog, DocumentSeries
from app.services.series import allocate_number
from tests.conftest import PASSWORD, login


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.headers["X-Correlation-Id"]


def test_login_failure_is_audited_and_uses_error_format(client, org_a, session_factory):
    r = client.post(
        "/api/v1/auth/token",
        data={"username": org_a["admin_email"], "password": "errada-123"},
        headers={"X-Correlation-Id": "abc-123"},
    )
    assert r.status_code == 401
    err = r.json()["error"]
    assert err["code"] == "auth.invalid_credentials"
    assert err["correlation_id"] == "abc-123"
    with session_factory() as db:
        log = db.scalar(select(AuditLog).where(AuditLog.action == "login_failed"))
        assert log is not None and log.correlation_id == "abc-123"


def test_me_lists_company(client, org_a):
    headers = login(client, org_a["admin_email"])
    me = client.get("/api/v1/auth/me", headers=headers).json()
    assert me["is_tenant_admin"] is True
    assert [c["id"] for c in me["companies"]] == [org_a["company_id"]]
    assert me["companies"][0]["roles"] == ["company_admin"]


def test_requires_token(client):
    r = client.get("/api/v1/companies")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "http_401"


def test_tenant_isolation(client, org_a, org_b):
    headers_b = login(client, org_b["admin_email"])
    # Admin da organização B não vê a empresa da organização A.
    r = client.get("/api/v1/companies/current", headers={**headers_b, "X-Company-Id": org_a["company_id"]})
    assert r.status_code == 404
    companies = client.get("/api/v1/companies", headers=headers_b).json()
    assert {c["id"] for c in companies} == {org_b["company_id"]}
    # Nem consegue atribuir perfis na empresa de A.
    me_b = client.get("/api/v1/auth/me", headers=headers_b).json()
    roles_b = client.get("/api/v1/roles", headers=headers_b).json()
    r = client.post(
        f"/api/v1/users/{me_b['id']}/assignments",
        json={"company_id": org_a["company_id"], "role_id": roles_b[0]["id"]},
        headers=headers_b,
    )
    assert r.status_code == 404


def test_user_permissions_by_role(client, org_a):
    admin = login(client, org_a["admin_email"])
    company_hdr = {"X-Company-Id": org_a["company_id"]}

    r = client.post(
        "/api/v1/users",
        json={"email": "auditor@orga.example.com", "full_name": "Auditor", "password": PASSWORD},
        headers=admin,
    )
    assert r.status_code == 201, r.text
    auditor_id = r.json()["id"]

    auditor = login(client, "auditor@orga.example.com")
    # Sem perfil na empresa: sem acesso.
    assert client.get("/api/v1/series", headers={**auditor, **company_hdr}).status_code == 403

    role_id = next(r["id"] for r in client.get("/api/v1/roles", headers=admin).json() if r["code"] == "auditor")
    r = client.post(
        f"/api/v1/users/{auditor_id}/assignments",
        json={"company_id": org_a["company_id"], "role_id": role_id},
        headers=admin,
    )
    assert r.status_code == 201, r.text

    assert client.get("/api/v1/series", headers={**auditor, **company_hdr}).status_code == 200
    r = client.post(
        "/api/v1/series",
        json={"doc_type": "FT", "code": "A", "fiscal_year": 2026},
        headers={**auditor, **company_hdr},
    )
    assert r.status_code == 403
    # Operações de administração da organização também estão vedadas.
    assert client.get("/api/v1/users", headers=auditor).status_code == 403


def test_blocked_user_cannot_use_token(client, org_a):
    admin = login(client, org_a["admin_email"])
    uid = client.post(
        "/api/v1/users", json={"email": "x@orga.example.com", "full_name": "Xavier", "password": PASSWORD}, headers=admin
    ).json()["id"]
    token = login(client, "x@orga.example.com")
    client.patch(f"/api/v1/users/{uid}", json={"status": "blocked"}, headers=admin)
    assert client.get("/api/v1/auth/me", headers=token).status_code == 401


def test_series_numbering(client, org_a, session_factory):
    headers = {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]}
    r = client.post(
        "/api/v1/series",
        json={"doc_type": "ft", "code": "a", "fiscal_year": 2026, "is_default": True},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    series_id = r.json()["id"]
    assert r.json()["doc_type"] == "FT" and r.json()["code"] == "A"

    dup = client.post("/api/v1/series", json={"doc_type": "FT", "code": "A", "fiscal_year": 2026}, headers=headers)
    assert dup.status_code == 409
    bad = client.post("/api/v1/series", json={"doc_type": "ZZ", "code": "A", "fiscal_year": 2026}, headers=headers)
    assert bad.status_code == 422 and bad.json()["error"]["field"] == "doc_type"

    with session_factory() as db:
        assert allocate_number(db, series_id, org_a["company_id"]).formatted == "FT A2026/1"
        db.rollback()  # transacção falhada não consome o número
        assert allocate_number(db, series_id, org_a["company_id"]).number == 1
        assert allocate_number(db, series_id, org_a["company_id"]).number == 2
        db.commit()

    # Pedidos concorrentes nunca recebem o mesmo número.
    def take(_):
        with session_factory() as db:
            n = allocate_number(db, series_id, org_a["company_id"]).number
            db.commit()
            return n

    with ThreadPoolExecutor(max_workers=8) as pool:
        numbers = list(pool.map(take, range(40)))
    assert sorted(numbers) == list(range(3, 43))

    # Série fechada deixa de numerar.
    assert client.post(f"/api/v1/series/{series_id}/close", headers=headers).status_code == 200
    with session_factory() as db:
        series = db.scalar(select(DocumentSeries).where(DocumentSeries.id == series_id))
        assert series.status == "closed"
        try:
            allocate_number(db, series_id, org_a["company_id"])
            raise AssertionError("devia falhar")
        except Exception as exc:
            assert getattr(exc, "code", None) == "series.unavailable"


def test_audit_log_endpoint(client, org_a):
    headers = {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]}
    client.patch("/api/v1/companies/current", json={"nif": "5000000000"}, headers=headers)
    page = client.get("/api/v1/audit-logs", params={"entity": "company"}, headers=headers).json()
    assert page["total"] == 1
    assert page["items"][0]["changes"] == {"nif": {"old": None, "new": "5000000000"}}
