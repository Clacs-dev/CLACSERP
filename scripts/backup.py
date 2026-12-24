"""Cópias de segurança da base indicada em DATABASE_URL.

python -m scripts.backup create [--dir PASTA] [--keep N]   faz a cópia e prova que se consegue repor
python -m scripts.backup verify FICHEIRO                   prova uma cópia antiga (não toca na base)
python -m scripts.backup restore FICHEIRO --yes            repõe na base de DATABASE_URL, que tem de estar vazia
"""

import argparse
import sys
from pathlib import Path

from app.core.config import get_settings
from app.core.database import SessionLocal, engine
from app.services import backup


def main() -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Cópias de segurança do CLACS ERP")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("--dir", default=settings.backup_dir or "data/backups")
    create.add_argument("--keep", type=int, default=settings.backup_keep)
    commands.add_parser("verify").add_argument("file", type=Path)
    restore = commands.add_parser("restore")
    restore.add_argument("file", type=Path)
    restore.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    target = engine.url.render_as_string(hide_password=True)
    try:
        if args.command == "create":
            if args.keep < 1:
                parser.error("--keep tem de ser pelo menos 1.")
            record = backup.run(SessionLocal, engine, args.dir, args.keep)
            if record.status != "ok":
                raise backup.BackupError(record.error)
            print(f"Cópia feita e reposta com sucesso: {Path(args.dir, record.filename)} "
                  f"({record.rows} registos, {record.size} bytes).")
        elif args.command == "verify":
            print(f"Cópia boa: {backup.verify(args.file)} registos repostos e iguais.")
        elif not args.yes:
            print(f"Vai repor {args.file} em {target}. Repita com --yes para confirmar.")
            return 1
        else:
            print(f"Repostos {backup.restore(engine, args.file)} registos em {target}.")
    except backup.BackupError as exc:
        print(f"ERRO: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
