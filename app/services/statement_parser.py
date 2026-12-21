"""Leitura de extractos bancários CSV e OFX (doc. mestre §6.4). Não conhece a base de dados.

Na dúvida recusa: um valor ou uma data mal interpretados estragam a reconciliação sem ninguém dar por isso.
"""

import csv
import html
import io
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from app.core.errors import AppError

MAX_LINES = 5000
CENT = Decimal("0.01")


@dataclass
class ParsedLine:
    line_date: date
    amount: Decimal
    description: str | None = None
    reference: str | None = None
    external_id: str | None = None
    balance: Decimal | None = None


@dataclass
class ParsedStatement:
    file_format: str
    lines: list[ParsedLine] = field(default_factory=list)
    period_start: date | None = None
    period_end: date | None = None
    closing_balance: Decimal | None = None
    currency: str | None = None


def _error(message: str, code: str = "treasury.statement_format") -> AppError:
    return AppError(code, message, 422, "file")


def _decode(content: bytes) -> str:
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("cp1252", errors="replace")


def parse_statement(content: bytes, decimal_sep: str | None = None) -> ParsedStatement:
    text = _decode(content)
    parsed = _parse_ofx(text) if re.search(r"<OFX>", text, re.I) else _parse_csv(text, decimal_sep)
    if not parsed.lines:
        raise _error("O extracto não tem movimentos.")
    if len(parsed.lines) > MAX_LINES:
        raise _error(f"O extracto tem mais de {MAX_LINES} linhas: importe períodos mais curtos.")
    dates = [line.line_date for line in parsed.lines]
    parsed.period_start = min([*dates, *([parsed.period_start] if parsed.period_start else [])])
    parsed.period_end = max([*dates, *([parsed.period_end] if parsed.period_end else [])])
    return parsed


# ---------------------------------------------------------------------------
# Números e datas
# ---------------------------------------------------------------------------
def _clean_number(raw: str) -> str:
    raw = re.sub(r"(?i)\b(AOA|KZ|USD|EUR)\b", "", raw.replace("\u2212", "-"))
    return re.sub(r"[\s\u00a0\u202f']", "", raw)


def _detect_decimal(values: list[str]) -> str:
    """Descobre se o ficheiro usa vírgula ou ponto decimal. `1.234` sozinho é ambíguo e é recusado."""
    found, ambiguous = set(), False
    for value in values:
        seps = re.findall(r"[.,]", value)
        if not seps:
            continue
        last = seps[-1]
        decimals = len(re.sub(r"\D+$", "", value).rsplit(last, 1)[1])
        if len(set(seps)) == 2 or decimals != 3:
            if seps.count(last) > 1:  # repetido: é separador de milhares
                found.add("," if last == "." else ".")
            else:
                found.add(last)
        elif len(seps) > 1:
            found.add("," if last == "." else ".")
        else:
            ambiguous = True
    if len(found) > 1:
        raise _error("O ficheiro mistura vírgula e ponto como separador decimal.")
    if found:
        return found.pop()
    if ambiguous:
        raise _error("Não se percebe se o separador decimal é vírgula ou ponto: indique-o.", "treasury.statement_decimal")
    return ","


def _number(raw: str, decimal_sep: str, where: str) -> Decimal:
    thousands = "." if decimal_sep == "," else ","
    value = raw.replace(thousands, "").replace(decimal_sep, ".")
    negative = value.startswith("(") and value.endswith(")")
    value = value.strip("()")
    if value.endswith("-"):
        value = "-" + value[:-1]
    try:
        number = Decimal(value)
        if not number.is_finite() or number != number.quantize(CENT):
            raise InvalidOperation
    except InvalidOperation:
        raise _error(f"{where}: valor inválido «{raw}».") from None
    return (-number if negative else number).quantize(CENT)


def _date(raw: str) -> date | None:
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw.strip()[:10], fmt).date()
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------
_HEADERS = {
    "date": ("data", "data movimento", "data mov", "data do movimento", "data operacao", "data lancamento", "date"),
    "value_date": ("data valor", "data-valor", "value date"),
    "description": ("descricao", "descritivo", "historico", "descricao do movimento", "description"),
    "reference": ("referencia", "ref", "no documento", "documento", "numero documento", "reference"),
    "amount": ("valor", "montante", "importancia", "amount"),
    "debit": ("debito", "debitos", "valor debito", "debit"),
    "credit": ("credito", "creditos", "valor credito", "credit"),
    "balance": ("saldo", "saldo contabilistico", "saldo disponivel", "balance"),
}


def _normalise(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"\((aoa|kz|usd|eur)\)", "", text)
    return re.sub(r"\s+", " ", text.replace(".", " ").replace("_", " ")).strip()


def _columns(row: list[str]) -> dict[str, int]:
    found: dict[str, int] = {}
    for i, cell in enumerate(row):
        name = _normalise(cell)
        for key, names in _HEADERS.items():
            if name in names and key not in found:
                found[key] = i
    if "date" not in found and "value_date" in found:
        found["date"] = found["value_date"]
    return found


def _parse_csv(text: str, decimal_sep: str | None) -> ParsedStatement:
    head = "\n".join(text.splitlines()[:40])
    delimiter = max(";\t,", key=head.count)
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    for start, row in enumerate(rows[:40]):
        cols = _columns(row)
        if "date" in cols and ("amount" in cols or ("debit" in cols and "credit" in cols)):
            break
    else:
        raise _error("Não encontrei o cabeçalho. São precisas as colunas Data e Valor (ou Débito e Crédito).")

    def cell(row, key):
        i = cols.get(key)
        return row[i].strip() if i is not None and i < len(row) else ""

    money_keys = [k for k in ("amount", "debit", "credit", "balance") if k in cols]
    body = [(n, row) for n, row in enumerate(rows[start + 1:], start + 2) if any(c.strip() for c in row)]
    # Rodapé («Saldo final», «Total»…): linhas finais sem data. No meio do ficheiro seriam um erro.
    while body and not re.search(r"\d", cell(body[-1][1], "date")):
        body.pop()
    numbers = {(n, k): _clean_number(cell(row, k)) for n, row in body for k in money_keys}
    sep = decimal_sep or _detect_decimal([v for v in numbers.values() if v])

    parsed = ParsedStatement("csv")
    for n, row in body:
        where = f"Linha {n}"
        line_date = _date(cell(row, "date"))
        if line_date is None:
            raise _error(f"{where}: data inválida «{cell(row, 'date')}». Use dia/mês/ano.")
        value = {k: _number(numbers[n, k], sep, where) if numbers[n, k] else None for k in money_keys}
        if "amount" in cols:
            amount = value["amount"]
        else:  # o débito sai, venha ou não já com sinal
            debit, credit = value["debit"] or Decimal(0), value["credit"] or Decimal(0)
            if debit and credit:
                raise _error(f"{where}: tem débito e crédito ao mesmo tempo.")
            amount = credit - abs(debit)
        if not amount:
            if value.get("balance") is not None:
                continue  # linha só de saldo (ex.: «Saldo anterior»)
            raise _error(f"{where}: falta o valor.")
        parsed.lines.append(ParsedLine(
            line_date, amount, cell(row, "description")[:300] or None, cell(row, "reference")[:100] or None,
            balance=value.get("balance")))
    parsed.closing_balance = _closing_from_balances(parsed.lines)
    return parsed


def _closing_from_balances(lines: list[ParsedLine]) -> Decimal | None:
    """Saldo final a partir da coluna Saldo, só se bater certo em todas as linhas (ordem crescente ou inversa)."""
    if not lines or any(line.balance is None for line in lines):
        return None
    for ordered in (lines, lines[::-1]):
        if all(a.balance + b.amount == b.balance for a, b in zip(ordered, ordered[1:])):
            # com uma só linha, ou ordem indistinguível, o resultado é o mesmo ou decide-se pela data
            if ordered[0].line_date <= ordered[-1].line_date:
                return ordered[-1].balance
    return None


# ---------------------------------------------------------------------------
# OFX (1.x SGML e 2.x XML)
# ---------------------------------------------------------------------------
def _parse_ofx(text: str) -> ParsedStatement:
    def tag(block: str, name: str) -> str | None:
        m = re.search(rf"<{name}>([^<\r\n]*)", block, re.I)
        return html.unescape(m.group(1)).strip() or None if m else None

    def ofx_date(raw: str | None) -> date | None:
        try:
            return datetime.strptime((raw or "")[:8], "%Y%m%d").date()
        except ValueError:
            return None

    if len(re.findall(r"<STMTRS>", text, re.I)) > 1:
        raise _error("O ficheiro OFX tem mais de uma conta: exporte uma de cada vez.")

    def amount_of(raw: str | None, where: str) -> Decimal:
        raw = _clean_number(raw or "")
        return _number(raw, "," if "," in raw and "." not in raw else ".", where)

    parsed = ParsedStatement("ofx", currency=tag(text, "CURDEF"))
    parsed.period_start, parsed.period_end = ofx_date(tag(text, "DTSTART")), ofx_date(tag(text, "DTEND"))
    ledger = re.search(r"<LEDGERBAL>.*?<BALAMT>([^<\r\n]*)", text, re.I | re.S)
    if ledger:
        parsed.closing_balance = amount_of(ledger.group(1), "Saldo final")
    for i, block in enumerate(re.split(r"<STMTTRN>", text, flags=re.I)[1:], 1):
        block = re.split(r"</STMTTRN>|</BANKTRANLIST>|<LEDGERBAL>", block, flags=re.I)[0]
        line_date = ofx_date(tag(block, "DTPOSTED"))
        if line_date is None:
            raise _error(f"Movimento {i}: data inválida.")
        amount = amount_of(tag(block, "TRNAMT"), f"Movimento {i}")
        if not amount:
            continue
        description = " ".join(p for p in (tag(block, "NAME"), tag(block, "MEMO")) if p)
        parsed.lines.append(ParsedLine(
            line_date, amount, description[:300] or None,
            (tag(block, "CHECKNUM") or tag(block, "REFNUM") or "")[:100] or None, (tag(block, "FITID") or "")[:100] or None))
    return parsed
