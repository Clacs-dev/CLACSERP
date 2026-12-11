from sqlalchemy import select

from app.core.catalog import SYSTEM_ROLES
from app.core.deps import user_permissions
from app.models import Role
from app.services.bootstrap import sync_system_roles
from tests.conftest import login


def test_sync_system_roles_restores_drifted_permissions(session_factory, org_a):
    t = org_a["tenant_id"]
    with session_factory() as db:
        admin_role = db.scalar(select(Role).where(Role.tenant_id == t, Role.code == "company_admin"))
        expected = len(SYSTEM_ROLES["company_admin"][1])
        assert len(admin_role.permissions) == expected

        # Simula um perfil criado antes de existirem permissões novas (deriva).
        admin_role.permissions = admin_role.permissions[:3]
        db.flush()
        assert len(admin_role.permissions) == 3

        sync_system_roles(db)
        db.refresh(admin_role)
        assert len(admin_role.permissions) == expected

        # O auditor fica só com permissões de leitura.
        auditor = db.scalar(select(Role).where(Role.tenant_id == t, Role.code == "auditor"))
        assert auditor.permissions and all(p.code.endswith(".read") for p in auditor.permissions)


def test_company_admin_user_regains_permission_after_sync(client, session_factory, org_a):
    """O cenário real: utilizador com o perfil company_admin (não é admin da organização)
    perde uma permissão nova por deriva e recupera-a ao re-sincronizar."""
    h = login(client, org_a["admin_email"])
    cid = org_a["company_id"]
    role = next(r for r in client.get("/api/v1/roles", headers=h).json() if r["code"] == "company_admin")
    u = client.post("/api/v1/users", json={
        "email": "operador@example.com", "full_name": "Operador", "password": "Operador-123",
    }, headers=h).json()
    assert client.post(f"/api/v1/users/{u['id']}/assignments",
                       json={"company_id": cid, "role_id": role["id"]}, headers=h).status_code == 201

    with session_factory() as db:
        admin_role = db.scalar(select(Role).where(Role.tenant_id == org_a["tenant_id"], Role.code == "company_admin"))
        admin_role.permissions = [p for p in admin_role.permissions if p.code != "exchange.rates.write"]
        db.flush()
        assert "exchange.rates.write" not in user_permissions(db, u["id"], cid)

        sync_system_roles(db)
        assert "exchange.rates.write" in user_permissions(db, u["id"], cid)
