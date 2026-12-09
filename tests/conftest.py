import os

os.environ.setdefault("SECRET_KEY", "test-secret-key-with-at-least-32-bytes!!")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.core.database import get_db, make_engine
from app.main import app
from app.models import Base
from app.services.bootstrap import BootstrapInput, bootstrap_tenant

PASSWORD = "Teste-12345"


@pytest.fixture()
def session_factory(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    yield factory
    engine.dispose()


@pytest.fixture()
def client(session_factory):
    def _get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    # Sem "with": o lifespan (que usa a base de dados real) não corre nos testes.
    yield TestClient(app)
    app.dependency_overrides.clear()


def make_tenant(session_factory, code: str):
    with session_factory() as db:
        tenant, company, admin = bootstrap_tenant(
            db,
            BootstrapInput(
                tenant_code=code,
                tenant_name=f"Org {code}",
                company_code=code,
                company_name=f"Empresa {code}",
                admin_email=f"admin@{code.lower()}.example.com",
                admin_password=PASSWORD,
            ),
        )
        db.commit()
        return {"tenant_id": tenant.id, "company_id": company.id, "admin_email": admin.email}


def login(client, email: str, password: str = PASSWORD) -> dict:
    r = client.post("/api/v1/auth/token", data={"username": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture()
def org_a(session_factory):
    return make_tenant(session_factory, "ORGA")


@pytest.fixture()
def org_b(session_factory):
    return make_tenant(session_factory, "ORGB")
