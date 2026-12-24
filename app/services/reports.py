"""Relatórios configuráveis (doc. mestre §15): escolhem-se os dados, as colunas, os filtros e os totais.

Só se pode pedir o que está em `DATASETS`; nada do que o utilizador escreve chega à base como SQL.
Os valores somam-se em Python (o SQLite guarda NUMERIC como texto — §13.1).

Valores em moedas diferentes não se somam: para totais, usar os campos em moeda base ou separar por moeda.
"""

import calendar
import csv
import io
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session

from app.core.catalog import SALES_DOC_TYPES
from app.core.clock import today
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import (
    Account,
    Customer,
    Employee,
    Item,
    ItemCategory,
    JournalEntry,
    JournalEntryLine,
    OpenItem,
    PurchaseInvoice,
    PurchaseInvoiceLine,
    ReportDefinition,
    SalesDocument,
    SalesDocumentLine,
    Salesperson,
    StockBalance,
    Supplier,
    TreasuryAccount,
    TreasuryMovement,
    Warehouse,
)
from app.services import audit, exchange
from app.services.accounts import money

MAX_SCAN = 100_000  # linhas lidas da base por relatório
ZERO = Decimal(0)
NUMERIC = ("number", "money", "doc_money")


@dataclass(frozen=True)
class Field:
    """`kind`: text | date | number | money (moeda base) | doc_money (moeda do documento, campo `currency`)."""

    label: str
    kind: str
    expr: object = None  # coluna da base; sem ela, o valor calcula-se com `calc`
    calc: Callable[[dict, "Env"], object] | None = None


class Env:
    """O que os campos calculados precisam: a empresa e os câmbios já consultados."""

    def __init__(self, db: Session, company):
        self.db, self.company, self._rates = db, company, {}

    def rate(self, row: dict) -> Decimal:
        key = (row["currency"], row["exchange_rate"], row["issue_date"] if row["exchange_rate"] is None else None)
        if key not in self._rates:
            self._rates[key] = exchange.document_rate(self.db, self.company, row["currency"], row["exchange_rate"], row["issue_date"])
        return self._rates[key]


@dataclass(frozen=True)
class Dataset:
    label: str
    permission: str
    source: Callable[[Select, str], Select]  # junta as tabelas e limita à empresa
    order: tuple
    fields: dict[str, Field]


def _sign(row: dict) -> int:
    """+1 factura, −1 nota de crédito, 0 o que não é venda (propostas, encomendas, guias, anulados)."""
    return 0 if row["status"] == "cancelled" else SALES_DOC_TYPES[row["doc_type"]].sign


def _base(column: str, signed: bool = False):
    return lambda row, env: money(row[column] * env.rate(row)) * (_sign(row) if signed else 1)


def _days_overdue(row: dict, _env: Env) -> Decimal:
    late = (today() - row["due_date"]).days if row["due_date"] and row["status"] != "settled" else 0
    return Decimal(max(late, 0))


_SALES = {
    "doc_type": Field("Tipo", "text", SalesDocument.doc_type),
    "doc_number": Field("Documento", "text", SalesDocument.doc_number),
    "status": Field("Estado", "text", SalesDocument.status),
    "issue_date": Field("Data", "date", SalesDocument.issue_date),
    "customer_name": Field("Cliente", "text", SalesDocument.customer_name),
    "customer_nif": Field("NIF", "text", SalesDocument.customer_nif),
    "salesperson": Field("Vendedor", "text", Salesperson.name),
    "cost_center_code": Field("Centro de custo", "text", SalesDocument.cost_center_code),
    "project_code": Field("Projecto", "text", SalesDocument.project_code),
    "currency": Field("Moeda", "text", SalesDocument.currency),
    "exchange_rate": Field("Câmbio", "number", SalesDocument.exchange_rate),
}
_PURCHASES = {
    "doc_number": Field("Documento", "text", PurchaseInvoice.doc_number),
    "supplier_invoice_number": Field("N.º do fornecedor", "text", PurchaseInvoice.supplier_invoice_number),
    "status": Field("Estado", "text", PurchaseInvoice.status),
    "issue_date": Field("Data", "date", PurchaseInvoice.invoice_date),
    "supplier_name": Field("Fornecedor", "text", Supplier.legal_name),
    "currency": Field("Moeda", "text", PurchaseInvoice.currency),
    "exchange_rate": Field("Câmbio", "number", PurchaseInvoice.exchange_rate),
}

DATASETS: dict[str, Dataset] = {
    "sales": Dataset(
        "Documentos de venda emitidos", "sales.reports.read",
        lambda q, cid: q.select_from(SalesDocument).outerjoin(Salesperson, Salesperson.id == SalesDocument.salesperson_id)
        .where(SalesDocument.company_id == cid, SalesDocument.number.is_not(None)),
        (SalesDocument.issue_date, SalesDocument.doc_number), {
            **_SALES,
            "due_date": Field("Vencimento", "date", SalesDocument.due_date),
            "tax_base": Field("Base tributável", "doc_money", SalesDocument.tax_base),
            "tax_total": Field("Imposto", "doc_money", SalesDocument.tax_total),
            "total": Field("Total", "doc_money", SalesDocument.total),
            "retention_total": Field("Retenção", "doc_money", SalesDocument.retention_total),
            "sales_value": Field("Vendas com imposto (moeda base)", "money", calc=_base("total", signed=True)),
            "sales_net_value": Field("Vendas sem imposto (moeda base)", "money", calc=_base("tax_base", signed=True)),
        }),
    "sales_lines": Dataset(
        "Linhas dos documentos de venda emitidos", "sales.reports.read",
        lambda q, cid: q.select_from(SalesDocumentLine).join(SalesDocument, SalesDocument.id == SalesDocumentLine.document_id)
        .outerjoin(Salesperson, Salesperson.id == SalesDocument.salesperson_id)
        .where(SalesDocument.company_id == cid, SalesDocument.number.is_not(None)),
        (SalesDocument.issue_date, SalesDocument.doc_number, SalesDocumentLine.line_no), {
            **_SALES,
            "item_code": Field("Artigo", "text", SalesDocumentLine.item_code),
            "description": Field("Descrição", "text", SalesDocumentLine.description),
            "unit_code": Field("Unidade", "text", SalesDocumentLine.unit_code),
            "quantity": Field("Quantidade", "number", SalesDocumentLine.quantity),
            "unit_price": Field("Preço unitário", "doc_money", SalesDocumentLine.unit_price),
            "discount_pct": Field("Desconto %", "number", SalesDocumentLine.discount_pct),
            "base_amount": Field("Valor sem imposto", "doc_money", SalesDocumentLine.base_amount),
            "line_total": Field("Valor com imposto", "doc_money", SalesDocumentLine.line_total),
            "sold_quantity": Field("Quantidade vendida (menos creditada)", "number",
                                   calc=lambda row, _: row["quantity"] * _sign(row)),
            "sales_net_value": Field("Vendas sem imposto (moeda base)", "money", calc=_base("base_amount", signed=True)),
        }),
    "purchases": Dataset(
        "Facturas de fornecedor", "purchasing.read",
        lambda q, cid: q.select_from(PurchaseInvoice).join(Supplier, Supplier.id == PurchaseInvoice.supplier_id)
        .where(PurchaseInvoice.company_id == cid),
        (PurchaseInvoice.invoice_date, PurchaseInvoice.doc_number), {
            **_PURCHASES,
            "due_date": Field("Vencimento", "date", PurchaseInvoice.due_date),
            "tax_base": Field("Base tributável", "doc_money", PurchaseInvoice.tax_base),
            "tax_total": Field("Imposto", "doc_money", PurchaseInvoice.tax_total),
            "total": Field("Total", "doc_money", PurchaseInvoice.total),
            "total_value": Field("Total (moeda base)", "money", calc=_base("total")),
        }),
    "purchase_lines": Dataset(
        "Linhas das facturas de fornecedor", "purchasing.read",
        lambda q, cid: q.select_from(PurchaseInvoiceLine)
        .join(PurchaseInvoice, PurchaseInvoice.id == PurchaseInvoiceLine.invoice_id)
        .join(Supplier, Supplier.id == PurchaseInvoice.supplier_id).where(PurchaseInvoice.company_id == cid),
        (PurchaseInvoice.invoice_date, PurchaseInvoice.doc_number, PurchaseInvoiceLine.item_code), {
            **_PURCHASES,
            "item_code": Field("Artigo", "text", PurchaseInvoiceLine.item_code),
            "description": Field("Descrição", "text", PurchaseInvoiceLine.description),
            "quantity": Field("Quantidade", "number", PurchaseInvoiceLine.quantity),
            "unit_price": Field("Preço unitário", "doc_money", PurchaseInvoiceLine.unit_price),
            "base_amount": Field("Valor sem imposto", "doc_money", PurchaseInvoiceLine.base_amount),
            "net_value": Field("Valor sem imposto (moeda base)", "money", calc=_base("base_amount")),
        }),
    "open_items": Dataset(
        "Contas correntes: documentos", "accounts.read",
        lambda q, cid: q.select_from(OpenItem).where(OpenItem.company_id == cid),
        (OpenItem.due_date, OpenItem.source_doc_number), {
            "kind": Field("Natureza", "text", OpenItem.kind),  # receivable | payable
            "party_name": Field("Entidade", "text", OpenItem.party_name),
            "doc_type": Field("Tipo", "text", OpenItem.source_doc_type),
            "doc_number": Field("Documento", "text", OpenItem.source_doc_number),
            "issue_date": Field("Data", "date", OpenItem.issue_date),
            "due_date": Field("Vencimento", "date", OpenItem.due_date),
            "status": Field("Estado", "text", OpenItem.status),
            "currency": Field("Moeda", "text", OpenItem.currency),
            "exchange_rate": Field("Câmbio", "number", OpenItem.exchange_rate),
            "original_amount": Field("Valor", "doc_money", OpenItem.original_amount),
            "settled_amount": Field("Liquidado", "doc_money", OpenItem.settled_amount),
            "balance": Field("Saldo", "doc_money", calc=lambda r, _: r["original_amount"] - r["settled_amount"]),
            "balance_value": Field("Saldo (moeda base)", "money",
                                   calc=lambda r, env: money((r["original_amount"] - r["settled_amount"]) * env.rate(r))),
            "days_overdue": Field("Dias de atraso", "number", calc=_days_overdue),
        }),
    "stock": Dataset(
        "Existências", "inventory.read",
        lambda q, cid: q.select_from(StockBalance).join(Item, Item.id == StockBalance.item_id)
        .join(Warehouse, Warehouse.id == StockBalance.warehouse_id)
        .outerjoin(ItemCategory, ItemCategory.id == Item.category_id).where(StockBalance.company_id == cid),
        (Item.code, Warehouse.code), {
            "warehouse": Field("Armazém", "text", Warehouse.code),
            "item_code": Field("Artigo", "text", Item.code),
            "description": Field("Descrição", "text", Item.description),
            "category": Field("Categoria", "text", ItemCategory.name),
            "quantity": Field("Quantidade", "number", StockBalance.quantity),
            "reserved": Field("Reservado", "number", StockBalance.reserved),
            "avg_cost": Field("Custo médio", "money", StockBalance.avg_cost),
            "value": Field("Valor", "money", calc=lambda r, _: money(r["quantity"] * r["avg_cost"])),
        }),
    "treasury": Dataset(
        "Movimentos de tesouraria", "treasury.read",
        lambda q, cid: q.select_from(TreasuryMovement).join(TreasuryAccount, TreasuryAccount.id == TreasuryMovement.account_id)
        .where(TreasuryMovement.company_id == cid),
        (TreasuryMovement.movement_date, TreasuryMovement.doc_number), {
            "movement_date": Field("Data", "date", TreasuryMovement.movement_date),
            "doc_number": Field("Movimento", "text", TreasuryMovement.doc_number),
            "account": Field("Conta", "text", TreasuryAccount.name),
            "category": Field("Categoria", "text", TreasuryMovement.category),
            "status": Field("Estado", "text", TreasuryMovement.status),
            "description": Field("Descrição", "text", TreasuryMovement.description),
            "counterparty": Field("Entidade", "text", TreasuryMovement.counterparty),
            "reference": Field("Referência", "text", TreasuryMovement.reference),
            "currency": Field("Moeda", "text", TreasuryAccount.currency),
            "direction": Field("Sentido (1 entrada, -1 saída)", "number", TreasuryMovement.direction),
            "amount": Field("Valor", "doc_money", TreasuryMovement.amount),
            "signed_amount": Field("Entrada (+) ou saída (−)", "doc_money", calc=lambda r, _: r["amount"] * r["direction"]),
        }),
    "journal": Dataset(
        "Lançamentos contabilísticos", "accounting.read",
        lambda q, cid: q.select_from(JournalEntryLine).join(JournalEntry, JournalEntry.id == JournalEntryLine.entry_id)
        .join(Account, Account.id == JournalEntryLine.account_id).where(JournalEntry.company_id == cid),
        (JournalEntry.entry_date, JournalEntry.doc_number, Account.code), {
            "entry_date": Field("Data", "date", JournalEntry.entry_date),
            "doc_number": Field("Lançamento", "text", JournalEntry.doc_number),
            "status": Field("Estado", "text", JournalEntry.status),
            "account_code": Field("Conta", "text", Account.code),
            "account_name": Field("Nome da conta", "text", Account.name),
            "nature": Field("Natureza", "text", Account.nature),
            "description": Field("Descrição", "text", JournalEntry.description),
            "cost_center": Field("Centro de custo", "text", JournalEntryLine.cost_center),
            "debit": Field("Débito", "money", JournalEntryLine.debit),
            "credit": Field("Crédito", "money", JournalEntryLine.credit),
            "balance": Field("Débito − crédito", "money", calc=lambda r, _: r["debit"] - r["credit"]),
        }),
    "customers": Dataset(
        "Clientes", "masterdata.customers.read",
        lambda q, cid: q.select_from(Customer).outerjoin(Salesperson, Salesperson.id == Customer.salesperson_id)
        .where(Customer.company_id == cid),
        (Customer.code,), {
            "code": Field("Código", "text", Customer.code), "name": Field("Nome", "text", Customer.name),
            "nif": Field("NIF", "text", Customer.nif), "city": Field("Cidade", "text", Customer.city),
            "email": Field("Email", "text", Customer.email), "phone": Field("Telefone", "text", Customer.phone),
            "salesperson": Field("Vendedor", "text", Salesperson.name),
            "currency": Field("Moeda", "text", Customer.currency),
            "payment_terms_days": Field("Prazo (dias)", "number", Customer.payment_terms_days),
            "credit_limit": Field("Limite de crédito", "doc_money", Customer.credit_limit),
            "status": Field("Estado", "text", Customer.status),
        }),
    "suppliers": Dataset(
        "Fornecedores", "purchasing.read",
        lambda q, cid: q.select_from(Supplier).where(Supplier.company_id == cid),
        (Supplier.code,), {
            "code": Field("Código", "text", Supplier.code), "name": Field("Nome", "text", Supplier.legal_name),
            "nif": Field("NIF", "text", Supplier.nif), "city": Field("Cidade", "text", Supplier.city),
            "country": Field("País", "text", Supplier.country), "email": Field("Email", "text", Supplier.email),
            "phone": Field("Telefone", "text", Supplier.phone), "currency": Field("Moeda", "text", Supplier.currency),
            "payment_terms_days": Field("Prazo (dias)", "number", Supplier.payment_terms_days),
            "status": Field("Estado", "text", Supplier.status),
        }),
    "items": Dataset(
        "Artigos", "masterdata.items.read",
        lambda q, cid: q.select_from(Item).outerjoin(ItemCategory, ItemCategory.id == Item.category_id)
        .where(Item.company_id == cid),
        (Item.code,), {
            "code": Field("Código", "text", Item.code), "description": Field("Descrição", "text", Item.description),
            "item_type": Field("Tipo", "text", Item.item_type), "category": Field("Categoria", "text", ItemCategory.name),
            "barcode": Field("Código de barras", "text", Item.barcode),
            "sale_price": Field("Preço de venda", "money", Item.sale_price),
            "status": Field("Estado", "text", Item.status),
        }),
    "employees": Dataset(
        "Colaboradores", "hr.read",
        lambda q, cid: q.select_from(Employee).where(Employee.company_id == cid),
        (Employee.code,), {
            "code": Field("Código", "text", Employee.code), "name": Field("Nome", "text", Employee.full_name),
            "department": Field("Departamento", "text", Employee.department),
            "position": Field("Função", "text", Employee.position),
            "contract_type": Field("Contrato", "text", Employee.contract_type),
            "hire_date": Field("Admissão", "date", Employee.hire_date),
            "currency": Field("Moeda", "text", Employee.currency),
            "base_salary": Field("Salário base", "doc_money", Employee.base_salary),
            "status": Field("Estado", "text", Employee.status),
        }),
}

PERIODS = ("today", "this_week", "this_month", "last_month", "this_quarter", "this_year", "last_year", "last_days", "next_days")
FUNCTIONS = {"sum": "Soma", "avg": "Média", "min": "Mínimo", "max": "Máximo", "count": "N.º de linhas"}


def _bad(message: str, field: str) -> AppError:
    return AppError("reports.definition", message, 422, field)


# ---------------------------------------------------------------------------
# Filtros
# ---------------------------------------------------------------------------
def period(name: str, days: int | None = None) -> tuple[date, date]:
    """Datas relativas ao dia em que o relatório corre, para um relatório guardado não envelhecer."""
    now = today()
    if name in ("last_days", "next_days"):
        if not days or not 1 <= days <= 3660:
            raise _bad("Indique `days` entre 1 e 3660.", "filters")
        return (now - timedelta(days=days - 1), now) if name == "last_days" else (now, now + timedelta(days=days - 1))
    if name == "today":
        return now, now
    if name == "this_week":
        monday = now - timedelta(days=now.weekday())
        return monday, monday + timedelta(days=6)
    if name in ("this_year", "last_year"):
        year = now.year - (name == "last_year")
        return date(year, 1, 1), date(year, 12, 31)
    if name == "this_quarter":
        first = now.replace(month=(now.month - 1) // 3 * 3 + 1, day=1)
        last_month = first.month + 2
        return first, date(now.year, last_month, calendar.monthrange(now.year, last_month)[1])
    if name == "last_month":
        now = now.replace(day=1) - timedelta(days=1)
    return now.replace(day=1), now.replace(day=calendar.monthrange(now.year, now.month)[1])


def _parse(field: Field, value, where: str):
    """O valor do filtro no tipo do campo."""
    try:
        if value is None or isinstance(value, (list, dict, bool)):
            raise ValueError
        if field.kind == "date":
            return date.fromisoformat(str(value))
        if field.kind in NUMERIC:
            number = Decimal(str(value))
            if not number.is_finite():
                raise ValueError
            return number
        return str(value)
    except (ValueError, InvalidOperation):
        raise _bad(f"Valor inválido para “{field.label}”: {value!r}.", where) from None


def _filter(dataset: Dataset, spec: dict) -> tuple[str, Callable[[object], bool], object]:
    """Devolve (campo, teste em Python, condição SQL ou None). O SQL só poupa leitura: o teste decide sempre."""
    field = _field(dataset, spec["field"], "filters")
    op, value = spec["op"], spec.get("value")
    expr = field.expr if field.kind in ("text", "date") else None
    if op == "empty":
        if not isinstance(value, bool):
            raise _bad("Em `empty`, o valor é true ou false.", "filters")
        return spec["field"], lambda v: (v is None or v == "") == value, None
    if op == "period":
        if field.kind != "date" or value not in PERIODS:
            raise _bad(f"`period` só serve em datas, com: {', '.join(PERIODS)}.", "filters")
        first, last = period(value, spec.get("days"))
        return spec["field"], lambda v: v is not None and first <= v <= last, expr.between(first, last)
    if op == "in":
        if not isinstance(value, list) or not 1 <= len(value) <= 500:
            raise _bad("Em `in`, o valor é uma lista com 1 a 500 valores.", "filters")
        wanted = {_parse(field, v, "filters") for v in value}
        return spec["field"], lambda v: v in wanted, expr.in_(wanted) if expr is not None else None
    if op == "contains":
        if field.kind != "text":
            raise _bad("`contains` só serve em campos de texto.", "filters")
        needle = _parse(field, value, "filters").casefold()
        return spec["field"], lambda v: needle in (v or "").casefold(), None
    wanted = _parse(field, value, "filters")
    if op == "eq":
        return spec["field"], lambda v: v == wanted, expr == wanted if expr is not None else None
    if op == "ne":
        return spec["field"], lambda v: v != wanted, or_(expr != wanted, expr.is_(None)) if expr is not None else None
    if field.kind == "text":
        raise _bad("`gte` e `lte` só servem em datas e números.", "filters")
    if op == "gte":
        return spec["field"], lambda v: v is not None and v >= wanted, expr >= wanted if expr is not None else None
    return spec["field"], lambda v: v is not None and v <= wanted, expr <= wanted if expr is not None else None


# ---------------------------------------------------------------------------
# Definição
# ---------------------------------------------------------------------------
def _field(dataset: Dataset, name: str, where: str) -> Field:
    if name not in dataset.fields:
        raise _bad(f"Campo desconhecido: {name}. Existem: {', '.join(dataset.fields)}.", where)
    return dataset.fields[name]


def _group_key(dataset: Dataset, text: str) -> tuple[str, str, str | None]:
    """`campo`, ou `campo:month` / `campo:year` numa data."""
    name, _, part = text.partition(":")
    field = _field(dataset, name, "group_by")
    if part and (field.kind != "date" or part not in ("month", "year")):
        raise _bad("Só as datas se agrupam por `:month` ou `:year`.", "group_by")
    label = field.label + {"month": " (mês)", "year": " (ano)"}.get(part, "")
    return name, label, part or None


def _currency_fixed(dataset: Dataset, definition: dict) -> bool:
    """A moeda está à vista: agrupada, ou filtrada a uma só."""
    if "currency" in definition["group_by"]:
        return True
    return any(f["field"] == "currency" and (f["op"] == "eq" or (f["op"] == "in" and len(set(map(str, f["value"]))) == 1))
               for f in definition["filters"] if f["op"] != "in" or isinstance(f["value"], list))


def get_dataset(ctx: CompanyContext, name: str) -> Dataset:
    dataset = DATASETS.get(name)
    if dataset is None:
        raise AppError("reports.unknown_dataset", f"Dados desconhecidos. Existem: {', '.join(DATASETS)}.", 422, "dataset")
    if not ctx.has(dataset.permission):
        raise AppError("auth.forbidden", f"Sem permissão para estes dados ({dataset.permission}).", 403, "dataset")
    return dataset


@dataclass
class Plan:
    columns: list[dict]  # key, label, kind
    filters: list
    groups: list[tuple[str, str, str | None]]
    totals: list[tuple[str, str | None, str]]  # chave, campo, função
    sort: list[tuple[str, bool]]


def plan(dataset: Dataset, definition: dict) -> Plan:
    """Verifica a definição toda antes de ler seja o que for."""
    grouped = bool(definition["group_by"] or definition["totals"])
    if grouped and definition["columns"]:
        raise _bad("Com `group_by` ou `totals`, as colunas são os grupos e os totais: deixe `columns` vazio.", "columns")
    groups = [_group_key(dataset, g) for g in definition["group_by"]]
    totals = []
    if grouped:
        columns = [{"key": g, "label": label, "kind": "text" if part else dataset.fields[name].kind}
                   for g, (name, label, part) in zip(definition["group_by"], groups)]
        for spec in definition["totals"]:
            func, name = spec["function"], spec.get("field")
            if func == "count":
                totals.append(("count", None, func))
                columns.append({"key": "count", "label": FUNCTIONS[func], "kind": "number"})
                continue
            field = _field(dataset, name or "", "totals")
            if field.kind not in NUMERIC and not (field.kind == "date" and func in ("min", "max")):
                raise _bad(f"“{field.label}” não se pode somar.", "totals")
            if field.kind == "doc_money" and not _currency_fixed(dataset, definition):
                raise _bad(f"“{field.label}” está na moeda de cada documento: agrupe por `currency`, filtre uma só moeda "
                           "ou use um campo em moeda base.", "totals")
            key = f"{func}_{name}"
            totals.append((key, name, func))
            columns.append({"key": key, "label": f"{FUNCTIONS[func]}: {field.label}", "kind": field.kind})
    else:
        names = definition["columns"] or list(dataset.fields)
        columns = [{"key": n, "label": _field(dataset, n, "columns").label, "kind": dataset.fields[n].kind} for n in names]
    keys = [c["key"] for c in columns]
    if len(set(keys)) != len(keys):
        raise _bad("Há colunas repetidas.", "columns")
    for spec in definition["sort"]:
        if spec["field"] not in keys:
            raise _bad(f"Só se ordena por uma coluna do relatório: {', '.join(keys)}.", "sort")
    return Plan(columns, [_filter(dataset, f) for f in definition["filters"]], groups, totals,
                [(s["field"], s["direction"] == "desc") for s in definition["sort"]])


# ---------------------------------------------------------------------------
# Execução
# ---------------------------------------------------------------------------
class _Row(dict):
    """Linha da base; os campos calculados só se calculam se alguém os pedir."""

    def __init__(self, values, dataset: Dataset, env: Env):
        super().__init__(values)
        self._dataset, self._env = dataset, env

    def __missing__(self, name):
        self[name] = value = self._dataset.fields[name].calc(self, self._env)
        return value


def _number(value):
    return Decimal(value) if isinstance(value, int) else value


def _rows(db: Session, ctx: CompanyContext, dataset: Dataset, p: Plan):
    stored = {n: f for n, f in dataset.fields.items() if f.expr is not None}
    query = dataset.source(select(*(f.expr for f in stored.values())), ctx.company.id)
    query = query.where(*(cond for *_, cond in p.filters if cond is not None)).order_by(*dataset.order).limit(MAX_SCAN + 1)
    env = Env(db, ctx.company)
    found = db.execute(query).all()  # tudo de uma vez: os câmbios em falta consultam-se a meio, na mesma ligação
    if len(found) > MAX_SCAN:
        raise AppError("reports.too_many_rows", f"O relatório passa de {MAX_SCAN} linhas: filtre, por exemplo, por período.", 422, "filters")
    for values in found:
        row = _Row(zip(stored, map(_number, values)), dataset, env)
        if all(test(row[name]) for name, test, _ in p.filters):
            yield row


def _group_value(row: dict, name: str, part: str | None):
    value = row[name]
    if part and value is not None:
        return f"{value.year:04d}-{value.month:02d}" if part == "month" else f"{value.year:04d}"
    return value


def _total(values: list, func: str, kind: str):
    if func == "count":
        return Decimal(len(values))
    values = [v for v in values if v is not None]
    if func == "sum":
        return sum(values, ZERO)
    if not values:
        return None
    if func == "avg":
        average = sum(values, ZERO) / len(values)
        return average.quantize(Decimal("0.0001")) if kind == "number" else money(average)
    return min(values) if func == "min" else max(values)


def run(db: Session, ctx: CompanyContext, dataset_name: str, definition: dict) -> dict:
    dataset = get_dataset(ctx, dataset_name)
    p = plan(dataset, definition)
    keys = [c["key"] for c in p.columns]
    rows = _rows(db, ctx, dataset, p)
    if p.groups or p.totals:
        groups: dict[tuple, list[list]] = {}
        for row in rows:
            key = tuple(_group_value(row, name, part) for name, _, part in p.groups)
            bucket = groups.setdefault(key, [[] for _ in p.totals])
            for values, (_, name, _) in zip(bucket, p.totals):
                values.append(row[name] if name else 1)
        if not groups and not p.groups:
            groups[()] = [[] for _ in p.totals]
        kinds = {c["key"]: c["kind"] for c in p.columns}
        out = [dict(zip(keys, [*key, *(_total(v, func, kinds[k]) for v, (k, _, func) in zip(bucket, p.totals))]))
               for key, bucket in groups.items()]
        for key in reversed(keys[:len(p.groups)]):
            _sort(out, key, False)
    else:
        out = [{k: row[k] for k in keys} for row in rows]
    for key, descending in reversed(p.sort):
        _sort(out, key, descending)
    return {"columns": p.columns, "rows": out, "total": len(out)}


def _sort(rows: list[dict], key: str, descending: bool) -> None:
    """Ordena mantendo a ordem anterior nos empates; os vazios ficam sempre no fim."""
    filled = sorted((r for r in rows if r[key] is not None), reverse=descending,
                    key=lambda r: r[key].casefold() if isinstance(r[key], str) else r[key])
    rows[:] = filled + [r for r in rows if r[key] is None]


# ---------------------------------------------------------------------------
# Saída
# ---------------------------------------------------------------------------
def json_rows(rows: list[dict]) -> list[dict]:
    """Os valores seguem como texto, como no resto da API, para não perderem casas decimais."""
    return [{k: str(v) if isinstance(v, Decimal) else v.isoformat() if isinstance(v, date) else v for k, v in r.items()}
            for r in rows]


def _safe(text: str) -> str:
    """Um nome que comece por =, +, - ou @ seria executado como fórmula ao abrir o CSV no Excel."""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def to_csv(result: dict) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow([c["label"] for c in result["columns"]])
    for row in result["rows"]:
        writer.writerow(["" if v is None else _safe(v) if isinstance(v, str) else v.isoformat() if isinstance(v, date) else str(v)
                         for v in row.values()])
    return buf.getvalue().encode("utf-8-sig")


_FORMATS = {"date": "dd/mm/yyyy", "money": "#,##0.00", "doc_money": "#,##0.00", "number": "#,##0.####"}


def to_xlsx(result: dict) -> bytes:
    book = Workbook(write_only=True)
    sheet = book.create_sheet("Relatório")
    sheet.freeze_panes = "A2"
    for i, column in enumerate(result["columns"], 1):
        sheet.column_dimensions[get_column_letter(i)].width = max(14, min(len(column["label"]) + 2, 40))

    def cell(value, kind: str = "text", bold: bool = False):
        c = WriteOnlyCell(sheet, value=ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value)
        if isinstance(value, str):
            c.data_type = "s"  # nunca fórmula
        elif kind in _FORMATS:
            c.number_format = _FORMATS[kind]
        if bold:
            c.font = Font(bold=True)
        return c

    sheet.append([cell(c["label"], bold=True) for c in result["columns"]])
    for row in result["rows"]:
        sheet.append([cell(row[c["key"]], c["kind"]) for c in result["columns"]])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


# ---------------------------------------------------------------------------
# Relatórios guardados
# ---------------------------------------------------------------------------
def visible(db: Session, ctx: CompanyContext) -> list[ReportDefinition]:
    """Os meus e os partilhados, desde que possa ver os dados de origem."""
    rows = db.scalars(select(ReportDefinition).where(
        ReportDefinition.company_id == ctx.company.id,
        or_(ReportDefinition.owner_id == ctx.user.id, ReportDefinition.shared.is_(True))).order_by(ReportDefinition.name)).all()
    return [r for r in rows if r.dataset in DATASETS and ctx.has(DATASETS[r.dataset].permission)]


def get(db: Session, ctx: CompanyContext, report_id: str, *, to_change: bool = False) -> ReportDefinition:
    report = db.get(ReportDefinition, report_id)
    if report is None or report.company_id != ctx.company.id or not (report.shared or report.owner_id == ctx.user.id):
        raise AppError("reports.not_found", "Relatório não encontrado.", 404)
    if to_change and report.owner_id != ctx.user.id and not ctx.user.is_tenant_admin:
        raise AppError("reports.not_owner", "Só quem criou o relatório o pode alterar ou apagar.", 403)
    return report


def save(db: Session, ctx: CompanyContext, report: ReportDefinition | None, data: dict) -> ReportDefinition:
    plan(get_dataset(ctx, data["dataset"]), data["definition"])
    if report is None:
        report = ReportDefinition(tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, owner_id=ctx.user.id,
                                  created_by=ctx.user.id)
        db.add(report)
        action = "create"
    else:
        action = "update"
    if db.scalar(select(ReportDefinition.id).where(
            ReportDefinition.company_id == ctx.company.id, ReportDefinition.owner_id == report.owner_id,
            ReportDefinition.name == data["name"], ReportDefinition.id != report.id)):
        raise AppError("reports.duplicate_name", "Já existe um relatório com este nome.", 409, "name")
    for key, value in data.items():
        setattr(report, key, value)
    report.updated_by = ctx.user.id
    db.flush()
    log(db, ctx, action, report)
    return report


def log(db: Session, ctx: CompanyContext, action: str, report: ReportDefinition) -> None:
    audit.record(db, action=action, entity="report_definition", entity_id=report.id, tenant_id=report.tenant_id,
                 company_id=report.company_id, user_id=ctx.user.id,
                 changes={"name": report.name, "dataset": report.dataset, "shared": report.shared})
