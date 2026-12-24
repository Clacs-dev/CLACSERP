import os
import uuid
from contextlib import contextmanager

os.environ.setdefault("SECRET_KEY", "test-secret-key-with-at-least-32-bytes!!")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import String, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.database import get_db, make_engine
from app.main import app
from app.models import Base
from app.services.bootstrap import BootstrapInput, bootstrap_tenant

PASSWORD = "Teste-12345"


@event.listens_for(Base, "before_insert", propagate=True)
@event.listens_for(Base, "before_update", propagate=True)
def _check_lengths(_mapper, _conn, obj):
    """O SQLite aceita textos maiores do que a coluna; o PostgreSQL recusa-os. Falha já nos testes."""
    for attr in inspect(obj).mapper.column_attrs:
        column, value = attr.columns[0], getattr(obj, attr.key)
        if isinstance(column.type, String) and column.type.length and isinstance(value, str):
            assert len(value) <= column.type.length, f"{column} aceita {column.type.length}, recebeu {len(value)}: {value!r}"


@contextmanager
def empty_database(tmp_path, name="test"):
    """SQLite por omissão. Com TEST_DATABASE_URL usa PostgreSQL, num esquema novo por teste que é apagado no fim."""
    pg_url = os.environ.get("TEST_DATABASE_URL")
    if pg_url:
        schema = f"test_{uuid.uuid4().hex}"
        admin = make_engine(pg_url)
        with admin.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {schema}"))
        options = f"-csearch_path={schema} -clock_timeout=4000"
        engine = make_engine(make_url(pg_url).update_query_dict({"options": options}))
    else:
        engine = make_engine(f"sqlite:///{tmp_path / f'{name}.db'}")
    yield engine
    engine.dispose()
    if pg_url:
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


@pytest.fixture()
def session_factory(tmp_path):
    with empty_database(tmp_path) as engine:
        Base.metadata.create_all(engine, checkfirst=False)  # base sempre vazia
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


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
