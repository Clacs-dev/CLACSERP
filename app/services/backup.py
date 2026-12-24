"""Cópias de segurança de toda a base e teste da sua reposição (doc. mestre §12.4, §17).

Uma cópia é um ficheiro de texto comprimido, uma linha por registo: serve tanto para SQLite como para PostgreSQL
e não precisa do `pg_dump`. Só conta como boa depois de reposta numa base vazia e comparada registo a registo.

ATENÇÃO: o ficheiro tem todos os dados (clientes, salários, resumos das senhas). Guardar em local protegido.
"""

import base64
import gzip
import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Callable, Iterator
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path

from sqlalchemy import (JSON, Boolean, Column, Date, DateTime, Engine, Integer, LargeBinary, MetaData, String, Table, Text, Time,
                        func, inspect, select)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.clock import LUANDA
from app.core.config import get_settings
from app.core.database import current_revision, head_revision, make_engine, upgrade_database
from app.models import BackupRun, Base
from app.models.base import DecimalType, utcnow

logger = logging.getLogger("clacs.backup")

FORMAT = 1
BATCH = 500
PATTERN = "clacs-*.jsonl.gz"
EXCLUDED = {"backup_runs"}  # o registo das cópias é deste servidor, não dos dados


class BackupError(Exception):
    """Mensagem já pronta a mostrar."""


# ---------------------------------------------------------------------------
# Tipos: o ficheiro descreve as suas próprias colunas, para se ler mesmo depois de o programa mudar
# ---------------------------------------------------------------------------
def _type_name(column: Column) -> str:
    kind = column.type
    if isinstance(kind, DecimalType):
        return f"decimal:{kind.precision}:{kind.scale}"
    for cls, name in ((JSON, "json"), (LargeBinary, "bytes"), (Boolean, "bool"), (DateTime, "datetime"), (Date, "date"),
                      (Time, "time"), (Integer, "int"), (Text, "text"), (String, "text")):
        if isinstance(kind, cls):
            return name
    raise BackupError(f"Tipo de coluna sem suporte nas cópias: {column}")


def _type_from(name: str):
    if name.startswith("decimal:"):
        _, precision, scale = name.split(":")
        return DecimalType(int(precision), int(scale))
    return {"json": JSON(none_as_null=True), "bytes": LargeBinary(), "bool": Boolean(), "datetime": DateTime(timezone=True),
            "date": Date(), "time": Time(), "int": Integer(), "text": Text()}[name]


def _encode(value, kind: str):
    if value is None or kind in ("json", "bool", "int", "text"):
        return value
    if kind == "bytes":
        return base64.b64encode(value).decode("ascii")
    if kind == "datetime":  # o SQLite devolve sem fuso; os valores são sempre UTC
        aware = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return aware.astimezone(timezone.utc).isoformat()
    if kind.startswith("decimal:"):
        return format(value.quantize(Decimal(1).scaleb(-int(kind.rsplit(":", 1)[1]))), "f")
    return value.isoformat()


def _decode(value, kind: str):
    if value is None:
        return None
    if kind == "bytes":
        return base64.b64decode(value)
    if kind.startswith("decimal:"):
        return Decimal(value)
    parse = {"datetime": datetime.fromisoformat, "date": date.fromisoformat, "time": time.fromisoformat}.get(kind)
    return parse(value) if parse else value


def _describe() -> dict[str, dict]:
    """Tabelas pela ordem em que se podem repor (primeiro as referidas pelas outras)."""
    out = {}
    for table in Base.metadata.sorted_tables:
        if table.name not in EXCLUDED:
            out[table.name] = {
                "columns": {c.name: _type_name(c) for c in table.columns},
                "key": [c.name for c in table.primary_key],
                # colunas que apontam para a própria tabela: preenchem-se no fim
                "self": sorted({fk.parent.name for fk in table.foreign_keys if fk.column.table is table})}
    return out


def _tables(described: dict[str, dict]) -> dict[str, Table]:
    meta = MetaData()
    return {name: Table(name, meta, *(Column(c, _type_from(k), primary_key=c in spec["key"]) for c, k in spec["columns"].items()))
            for name, spec in described.items()}


class _Tally:
    """Contagem e resumo de uma tabela, iguais seja qual for a ordem dos registos."""

    def __init__(self):
        self.rows, self.digest = 0, 0

    def add(self, line: str) -> None:
        self.rows += 1
        self.digest = (self.digest + int.from_bytes(hashlib.sha256(line.encode("utf-8")).digest())) % (1 << 256)

    def out(self) -> list:
        return [self.rows, f"{self.digest:064x}"]


def _line(table: str, values: list) -> str:
    return json.dumps([table, values], ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _read(conn, described: dict[str, dict]) -> Iterator[tuple[str, str]]:
    """Todos os registos, já em texto. Vai lendo aos poucos: não carrega a base em memória."""
    tables = _tables(described)
    for name, spec in described.items():
        kinds = list(spec["columns"].values())
        result = conn.execution_options(stream_results=True, yield_per=BATCH).execute(select(tables[name]))
        for row in result:
            yield name, _line(name, [_encode(v, k) for v, k in zip(row, kinds)])


# ---------------------------------------------------------------------------
# Criar
# ---------------------------------------------------------------------------
def create(engine: Engine, path: Path) -> int:
    """Escreve a cópia em `path` e devolve quantos registos tem. O ficheiro só aparece com o nome final se ficar completo."""
    described = _describe()
    partial = path.with_name(path.name + ".tmp")
    tallies = {name: _Tally() for name in described}
    try:
        with engine.connect() as conn:
            if conn.dialect.name == "postgresql":
                conn = conn.execution_options(isolation_level="REPEATABLE READ")
            else:
                conn.exec_driver_sql("BEGIN")  # fotografia única: o que mudar durante a cópia não entra a meio
            revision = current_revision(conn)
            if revision != head_revision():
                raise BackupError("A base não está na versão deste programa: corra primeiro `alembic upgrade head`.")
            with gzip.open(partial, "wt", encoding="utf-8", newline="\n") as out:
                out.write(json.dumps({"format": FORMAT, "revision": revision, "created_at": utcnow().isoformat(),
                                      "tables": described}) + "\n")
                for name, line in _read(conn, described):
                    tallies[name].add(line)
                    out.write(line + "\n")
                out.write(json.dumps({"end": {name: t.out() for name, t in tallies.items()}}) + "\n")
            conn.rollback()
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)
    return sum(t.rows for t in tallies.values())


# ---------------------------------------------------------------------------
# Repor
# ---------------------------------------------------------------------------
def _ensure_empty(engine: Engine) -> None:
    names = inspect(engine).get_table_names()
    with engine.connect() as conn:
        for name in names:
            if name != "alembic_version" and conn.scalar(select(func.count()).select_from(Table(name, MetaData()))):
                raise BackupError(f"A base de destino já tem dados ({name}). Só se repõe numa base vazia; nada foi alterado.")


def restore(engine: Engine, path: Path) -> int:
    """Repõe numa base VAZIA, confirma registo a registo e só depois a actualiza para a versão deste programa."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as src:
            header = json.loads(src.readline())
            if header.get("format") != FORMAT:
                raise BackupError("O ficheiro não é uma cópia deste programa, ou é de uma versão mais recente.")
            _ensure_empty(engine)
            upgrade_database(header["revision"], on=engine)
            _ensure_empty(engine)
            expected = _load(engine, header["tables"], src)
    except (OSError, EOFError, ValueError, KeyError, AttributeError) as exc:
        raise BackupError(f"O ficheiro está incompleto ou estragado ({type(exc).__name__}).") from exc
    tallies = {name: _Tally() for name in header["tables"]}
    with engine.connect() as conn:
        for name, line in _read(conn, header["tables"]):
            tallies[name].add(line)
    wrong = [name for name, tally in tallies.items() if tally.out() != expected[name]]
    if wrong:
        raise BackupError(f"A base reposta não é igual à cópia em: {', '.join(wrong)}.")
    upgrade_database(on=engine)
    return sum(t.rows for t in tallies.values())


def _load(engine: Engine, described: dict[str, dict], lines) -> dict:
    tables, later, end = _tables(described), [], None
    with engine.begin() as conn:
        batch, current = [], None

        def flush():
            if batch:
                conn.execute(tables[current].insert(), batch)
                batch.clear()

        for line in lines:
            entry = json.loads(line)
            if isinstance(entry, dict):
                end = entry["end"]
                break
            name, values = entry
            if name != current or len(batch) >= BATCH:
                flush()
                current = name
            spec = described[name]
            row = {c: _decode(v, k) for (c, k), v in zip(spec["columns"].items(), values, strict=True)}
            for column in spec["self"]:
                if row[column] is not None:
                    later.append((name, column, row["id"], row[column]))
                    row[column] = None
            batch.append(row)
        flush()
        if end is None:
            raise ValueError("sem fim")
        for name, column, row_id, value in later:
            table = tables[name]
            conn.execute(table.update().where(table.c.id == row_id).values({column: value}))
    return end


def verify(path: Path) -> int:
    """Prova de reposição: repõe numa base temporária, compara e apaga-a."""
    with tempfile.TemporaryDirectory(prefix="clacs-reposicao-") as folder:
        engine = make_engine(f"sqlite:///{Path(folder, 'teste.db').as_posix()}")
        try:
            return restore(engine, path)
        finally:
            engine.dispose()


# ---------------------------------------------------------------------------
# Cópia com registo, prova e limpeza das antigas
# ---------------------------------------------------------------------------
def _prune(folder: Path, keep: int) -> None:
    for old in sorted(folder.glob(PATTERN), reverse=True)[keep:]:  # o nome começa pela data
        old.unlink(missing_ok=True)


def run(session_factory: Callable[[], Session], engine: Engine, folder: str | Path, keep: int,
        auto_day: date | None = None) -> BackupRun | None:
    """None se a cópia automática deste dia já foi feita (ou está a ser feita) por outra instância."""
    folder = Path(folder)
    with session_factory() as db:
        record = BackupRun(auto_day=auto_day, status="running")
        db.add(record)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return None
        path = folder / f"clacs-{utcnow():%Y%m%d-%H%M%S}.jsonl.gz"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            record.rows = create(engine, path)
            record.filename, record.size = path.name, path.stat().st_size
            if verify(path) != record.rows:
                raise BackupError("A reposição de teste não trouxe todos os registos.")
            record.status, record.verified = "ok", True
            _prune(folder, keep)  # só se apagam as antigas depois de haver uma nova que presta
        except Exception as exc:  # noqa: BLE001 — fica registado e avisa-se; o serviço continua
            logger.exception("Falha na cópia de segurança.")
            record.status, record.error = "failed", str(exc)[:500] if isinstance(exc, BackupError) else type(exc).__name__
        record.finished_at = utcnow()
        db.commit()
        return record


def run_if_due(session_factory: Callable[[], Session], engine: Engine) -> BackupRun | None:
    settings, now = get_settings(), datetime.now(LUANDA)
    if not settings.backup_dir or now.hour < settings.backup_hour:
        return None
    with session_factory() as db:
        if db.scalar(select(BackupRun.id).where(BackupRun.auto_day == now.date())):
            return None
    return run(session_factory, engine, settings.backup_dir, settings.backup_keep, now.date())


def last(db: Session, status: str) -> BackupRun | None:
    return db.scalar(select(BackupRun).where(BackupRun.status == status).order_by(BackupRun.started_at.desc()).limit(1))
