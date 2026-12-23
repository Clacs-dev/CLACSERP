"""Extractos bancários em Excel (.xlsx)."""

import io
import zipfile
from datetime import date, datetime
from decimal import Decimal

import pytest
from openpyxl import Workbook

from app.core.errors import AppError
from app.services import statement_parser
from app.services.statement_parser import parse_statement
from tests.test_bank_reconciliation import api, bank  # noqa: F401

D = Decimal


def book(*sheets):
    wb = Workbook()
    wb.remove(wb.active)
    for i, rows in enumerate(sheets):
        ws = wb.create_sheet(f"Folha{i}")
        for row in rows:
            ws.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


HEAD = ["Data Mov.", "Descritivo", "Referência", "Débito", "Crédito", "Saldo"]
ROWS = [["Banco Exemplo"], ["Conta", 123], [], HEAD,
        [datetime(2026, 3, 2), "Depósito", 4501, None, 1500.5, 2500.5],
        [date(2026, 3, 5), "Comissão", None, 0.1 + 0.2, None, 2500.2],
        ["Saldo final", None, None, None, None, 2500.2]]


def test_native_numbers_and_dates():
    p = parse_statement(book([["Resumo"]], ROWS))
    assert p.file_format == "xlsx" and p.closing_balance == D("2500.20")
    assert [(ln.line_date, ln.amount) for ln in p.lines] == [(date(2026, 3, 2), D("1500.50")), (date(2026, 3, 5), D("-0.30"))]
    assert p.lines[0].reference == "4501" and p.lines[0].description == "Depósito"


def test_text_cells_follow_the_portuguese_format():
    p = parse_statement(book([["Data", "Valor", "Saldo"], ["02/03/2026", "1.500,50", 1234], ["03/03/2026", -1234, "0,00"]]))
    assert [ln.amount for ln in p.lines] == [D("1500.50"), D("-1234.00")]


@pytest.mark.parametrize("content", [
    book(ROWS, ROWS),                                                     # duas folhas com movimentos
    book([["Nome", "Idade"], ["Ana", 3]]),                                # não é um extracto
    book([["Data", "Valor"], [46000, 10]]),                               # data sem formato de data
    book([["Data", "Valor"], ["02/03/2026", 1.005]]),                     # mais de duas casas decimais
    b"PK\x03\x04estragado", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1antigo",
])
def test_doubtful_files_are_refused(content):
    with pytest.raises(AppError) as e:
        parse_statement(content)
    assert e.value.code == "treasury.statement_format"


def test_oversized_archive_is_refused_before_opening(monkeypatch):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", b"0" * 200_000)
    monkeypatch.setattr(statement_parser, "MAX_EXCEL_BYTES", 100_000)
    monkeypatch.setattr(statement_parser, "load_workbook", lambda *a, **k: pytest.fail("não devia abrir"))
    with pytest.raises(AppError):
        parse_statement(out.getvalue())


def test_import_through_the_api(api, bank):  # noqa: F811
    r = api.c.post("/api/v1/treasury/bank-statements", headers=api.h, data={"account_id": bank["id"]},
                   files={"file": ("marco.xlsx", book(ROWS))})
    assert r.status_code == 201, r.text
    assert r.json()["file_format"] == "xlsx" and len(r.json()["lines"]) == 2
