"""Cópias de segurança: criar, provar, repor e recusar o que não presta."""

import gzip
import json
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.database import current_revision, head_revision, upgrade_database
from app.models import AuditLog, BackupRun, DocumentArchive, ItemCategory, SalesDocument, Tenant, User
from app.services import backup
from tests.conftest import empty_database
from tests.test_accounts import _issue_ft, api, base  # noqa: F401


@pytest.fixture()
def session_factory(tmp_path):
    """Aqui a base nasce das migrações, como em produção: a cópia guarda a versão delas."""
    with empty_database(tmp_path) as engine:
        upgrade_database(on=engine)
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture()
def filled(api, base, session_factory):  # noqa: F811
    """Vendas, um PDF arquivado e uma categoria que aponta para outra criada depois dela."""
    doc = _issue_ft(api, base)
    with session_factory() as db:
        company = db.query(SalesDocument).one()
        ids = {"tenant_id": company.tenant_id, "company_id": company.company_id}
        db.add(ItemCategory(id="z-mae", code="Z", name="Mãe", **ids))
        db.flush()
        db.add(ItemCategory(id="a-filha", code="A", name="Filha", parent_id="z-mae", **ids))
        db.add(DocumentArchive(module="VENDAS", kind="sales", source_id="x", doc_type="FT", doc_number="FT 1", issue_date=date(2025, 1, 2),
                               year=2025, month=1, total=Decimal("1.10"), filename="ft.pdf", sha256="0" * 64,
                               content=b"%PDF\x00\xff", storage_key="x", **ids))
        db.commit()
    return doc


def _engine(factory):
    return factory.kw["bind"]


def _lines(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return f.read().splitlines()


def _write(path, lines):
    with gzip.open(path, "wt", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return path


def test_copy_and_restore_bring_everything_back(filled, session_factory, tmp_path):
    path = tmp_path / "clacs-1.jsonl.gz"
    rows = backup.create(_engine(session_factory), path)
    with empty_database(tmp_path, "reposta") as target:
        assert backup.restore(target, path) == rows > 100
        with sessionmaker(bind=target)() as db, session_factory() as old:
            assert db.get(ItemCategory, "a-filha").parent_id == "z-mae"
            assert db.query(DocumentArchive).filter_by(source_id="x").one().content == b"%PDF\x00\xff"
            new_doc, old_doc = db.get(SalesDocument, filled["id"]), old.get(SalesDocument, filled["id"])
            assert new_doc.total == old_doc.total == Decimal("11400.00")
            utc = lambda v: v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v  # noqa: E731
            assert utc(new_doc.issued_at) == utc(old_doc.issued_at)
            assert db.query(AuditLog).count() == old.query(AuditLog).count()
            assert db.query(User).one().password_hash == old.query(User).one().password_hash
        with pytest.raises(backup.BackupError, match="já tem dados"):
            backup.restore(target, path)


def test_damaged_files_are_refused(filled, session_factory, tmp_path):
    path = tmp_path / "clacs-1.jsonl.gz"
    backup.create(_engine(session_factory), path)
    lines = _lines(path)
    sale = next(i for i, line in enumerate(lines) if "11400.00" in line)
    changed = [*lines]
    changed[sale] = changed[sale].replace("11400.00", "11400.01", 1)
    cases = {"incompleto": lines[:-1], "não é igual": changed, "não é uma cópia": ['{"a": 1}']}
    for message, content in cases.items():
        with pytest.raises(backup.BackupError, match=message):
            backup.verify(_write(tmp_path / "mau.gz", content))
    whole = path.read_bytes()
    (tmp_path / "cortado.gz").write_bytes(whole[:len(whole) // 2])
    (tmp_path / "outro.gz").write_bytes(b"isto nao e gzip")
    for name in ("cortado.gz", "outro.gz", "nao-existe.gz"):
        with pytest.raises(backup.BackupError):
            backup.verify(tmp_path / name)


def test_copy_from_an_older_version_is_upgraded(filled, session_factory, tmp_path):
    """Uma cópia feita antes desta versão (sem as tabelas novas) repõe-se e fica actualizada."""
    path = tmp_path / "clacs-1.jsonl.gz"
    backup.create(_engine(session_factory), path)
    header, *rows, end = map(json.loads, _lines(path))
    new = {"alert_rules", "alert_runs", "report_definitions", "user_recovery_codes", "user_two_factor"}
    header["revision"] = "83a9b14dbae3"
    column = list(header["tables"]["tenants"]["columns"]).index("require_two_factor")
    del header["tables"]["tenants"]["columns"]["require_two_factor"]
    for name in new:
        del header["tables"][name]
    tallies, lines = {n: backup._Tally() for n in header["tables"]}, []
    for name, values in rows:
        if name in new:
            continue
        if name == "tenants":
            del values[column]
        lines.append(backup._line(name, values))
        tallies[name].add(lines[-1])
    old = _write(tmp_path / "antiga.gz", [json.dumps(header), *lines, json.dumps({"end": {n: t.out() for n, t in tallies.items()}})])
    with empty_database(tmp_path, "reposta") as target:
        assert backup.restore(target, old) == len(lines)
        with target.connect() as conn:
            assert current_revision(conn) == head_revision()
        with sessionmaker(bind=target)() as db:
            assert db.query(Tenant).one().require_two_factor is False


def test_recorded_run_verifies_and_keeps_only_the_newest(filled, session_factory, tmp_path):
    folder = tmp_path / "copias"
    folder.mkdir()
    for day in ("20240101", "20240102", "20240103"):
        (folder / f"clacs-{day}-000000.jsonl.gz").write_bytes(b"")
    (folder / "outro.txt").write_text("fica")
    record = backup.run(session_factory, _engine(session_factory), folder, keep=2)
    assert record.status == "ok" and record.verified and record.rows > 100 and record.finished_at
    assert sorted(p.name for p in folder.iterdir()) == ["clacs-20240103-000000.jsonl.gz", record.filename, "outro.txt"]


def test_failed_copy_deletes_nothing_and_is_recorded(session_factory, tmp_path, monkeypatch):
    old = tmp_path / "clacs-20240101-000000.jsonl.gz"
    old.write_bytes(b"")

    def _broken(_path):
        raise backup.BackupError("estragada")

    monkeypatch.setattr(backup, "verify", _broken)
    record = backup.run(session_factory, _engine(session_factory), tmp_path, keep=1)
    assert record.status == "failed" and record.error == "estragada" and old.exists()


def test_automatic_copy_once_a_day(session_factory, tmp_path, monkeypatch):
    class Clock(datetime):
        hour_now = 1

        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 5, 4, cls.hour_now, tzinfo=tz)

    engine, settings = _engine(session_factory), get_settings()
    monkeypatch.setattr(backup, "datetime", Clock)
    monkeypatch.setattr(backup, "create", lambda _e, path: path.write_bytes(b"x"))
    monkeypatch.setattr(backup, "verify", lambda _p: 1)
    monkeypatch.setattr(settings, "backup_dir", "")
    Clock.hour_now = 3
    assert backup.run_if_due(session_factory, engine) is None  # sem pasta, não há cópia
    monkeypatch.setattr(settings, "backup_dir", str(tmp_path / "c"))
    Clock.hour_now = 1
    assert backup.run_if_due(session_factory, engine) is None  # ainda é cedo
    Clock.hour_now = 3
    assert backup.run_if_due(session_factory, engine).status == "ok"
    assert backup.run_if_due(session_factory, engine) is None
    assert backup.run(session_factory, engine, tmp_path, 1, date(2026, 5, 4)) is None  # outra instância ao mesmo tempo
    with session_factory() as db:
        assert db.query(BackupRun).count() == 1


def test_database_behind_the_program_is_not_copied(session_factory, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "head_revision", lambda: "futura")
    with pytest.raises(backup.BackupError, match="alembic upgrade head"):
        backup.create(_engine(session_factory), tmp_path / "c.gz")
    assert not list(tmp_path.glob("c.gz*"))
