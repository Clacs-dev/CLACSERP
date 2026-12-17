"""Arquivo digital: arquivamento, exportação ZIP e links públicos de validação (DP 71/23)."""

import io
import types
import zipfile
from datetime import date, timedelta
from decimal import Decimal

from app.models import Company
from app.models.base import utcnow
from app.services import archive
from app.services.archive_storage import sha256_hex
from tests.conftest import make_tenant

PDF = b"%PDF-1.4\n% documento de teste\n%%EOF\n"


def _ctx(db, company_id):
    return types.SimpleNamespace(company=db.get(Company, company_id), user=types.SimpleNamespace(id="user-test"))


def _seed(db, ctx, *, source_id="doc-1", number="FT 2026/1"):
    return archive._upsert(
        db, tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, kind="sales",
        source_id=source_id, doc_type="FT", doc_number=number, party_id=None,
        party_name="Cliente X", party_nif="5000000000", issue_date=date(2026, 3, 15),
        currency="AOA", total=Decimal("1234.56"), pdf=PDF, fiscal_hash="ABCD",
    )


def test_upsert_list_and_integrity(session_factory):
    org = make_tenant(session_factory, "ARCH1")
    with session_factory() as db:
        ctx = _ctx(db, org["company_id"])
        _seed(db, ctx)
        db.commit()
        rows = archive.list_archives(db, org["company_id"], year=2026, month=3)
        assert len(rows) == 1
        a = rows[0]
        assert a.module == "VENDAS"
        assert a.sha256 == sha256_hex(PDF)
        assert archive.get_pdf(a) == PDF
        assert archive.validation_payload(db, a)["integridade_ok"] is True
    # idempotente: re-arquivar a mesma origem não duplica
    with session_factory() as db:
        ctx = _ctx(db, org["company_id"])
        _seed(db, ctx)
        db.commit()
        assert len(archive.list_archives(db, org["company_id"])) == 1


def test_export_zip(session_factory):
    org = make_tenant(session_factory, "ARCH2")
    with session_factory() as db:
        ctx = _ctx(db, org["company_id"])
        _seed(db, ctx)
        db.commit()
        data = archive.build_zip(db, org["company_id"], year=2026)
    zf = zipfile.ZipFile(io.BytesIO(data))
    names = zf.namelist()
    assert "MANIFESTO.csv" in names
    assert "SHA256SUMS.txt" in names
    assert any(n == "2026/03/FT/FT-2026-1.pdf" for n in names)


def test_public_share_validation(session_factory, client):
    org = make_tenant(session_factory, "ARCH3")
    with session_factory() as db:
        ctx = _ctx(db, org["company_id"])
        a = _seed(db, ctx)
        share = archive.create_share(db, ctx, a, visibility="public", expires_at=None,
                                     emails=[], note=None, send=False)
        token = share.token
        db.commit()
    r = client.get(f"/api/v1/public/d/{token}/json")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["numero"] == "FT 2026/1"
    assert body["integridade_ok"] is True
    assert client.get(f"/api/v1/public/d/{token}").status_code == 200  # página HTML
    assert client.get(f"/api/v1/public/d/{token}/pdf").status_code == 200
    assert client.get("/api/v1/public/d/token-invalido/json").status_code == 404


def test_restricted_share_access(session_factory, client):
    org = make_tenant(session_factory, "ARCH4")
    with session_factory() as db:
        ctx = _ctx(db, org["company_id"])
        a = _seed(db, ctx)
        share = archive.create_share(db, ctx, a, visibility="restricted", expires_at=None,
                                     emails=["alguem@exemplo.ao"], note=None, send=False)
        share_token = share.token
        rcpt_token = share.recipients[0].token
        db.commit()
    # token da partilha restrita → parede (sem acesso directo)
    assert client.get(f"/api/v1/public/d/{share_token}/json").status_code == 403
    assert client.get(f"/api/v1/public/d/{share_token}").status_code == 200  # mostra o formulário de pedido
    # token pessoal do destinatário → acesso concedido
    assert client.get(f"/api/v1/public/d/{rcpt_token}/json").status_code == 200


def test_expired_and_revoked_share(session_factory, client):
    org = make_tenant(session_factory, "ARCH5")
    with session_factory() as db:
        ctx = _ctx(db, org["company_id"])
        a = _seed(db, ctx)
        expired = archive.create_share(db, ctx, a, visibility="public",
                                       expires_at=utcnow() - timedelta(hours=1), emails=[], note=None, send=False)
        live = archive.create_share(db, ctx, a, visibility="public", expires_at=None,
                                    emails=[], note=None, send=False)
        archive.revoke_share(db, live)
        expired_token, revoked_token = expired.token, live.token
        db.commit()
    assert client.get(f"/api/v1/public/d/{expired_token}/json").status_code == 410
    assert client.get(f"/api/v1/public/d/{revoked_token}/json").status_code == 410
