"""Importação de dados por Excel (.xlsx) ou CSV (doc. mestre §13: migração de outros sistemas).

Uma folha, com os títulos das colunas na primeira linha. Ou entra o ficheiro todo ou não entra nada: havendo um erro
em qualquer linha, devolve-se a lista dos erros e nada fica gravado. Colunas desconhecidas são erro, para não se
perderem dados sem ninguém dar por isso. As ligações (unidade, imposto, armazém...) fazem-se pelo código.
"""

import csv
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import Customer, Item, ItemCategory, PriceList, Salesperson, StorageLocation, Supplier, TaxCode, Unit, Warehouse
from app.schemas.inventory import LocationIn, MovementIn
from app.schemas.masterdata import CustomerIn, ItemIn
from app.schemas.purchasing import SupplierIn
from app.services import audit, inventory, locations, lots
from app.services.statement_parser import MAX_EXCEL_BYTES, _decode, _excel_cell, _normalise, _Number

MAX_ROWS = 5000
MAX_ERRORS = 200


# ---------------------------------------------------------------------------
# Colunas de cada importação
# ---------------------------------------------------------------------------
@dataclass(eq=False)
class Column:
    field: str
    label: str
    kind: str = "text"  # text, number, integer, date, bool, choice, ref
    required: bool = False
    also: tuple[str, ...] = ()
    choices: dict[str, str] = field(default_factory=dict)
    ref: type | None = None
    help: str = ""


STATES = {"activo": "active", "ativo": "active", "inactivo": "inactive", "inativo": "inactive", "bloqueado": "blocked"}
ITEM_TYPES = {"mercadoria": "merchandise", "materia-prima": "raw_material", "produto acabado": "finished_product",
              "consumivel": "consumable", "activo": "asset", "servico": "service"}
TRACKING = {"nao": "none", "lote": "lot", "serie": "serial"}


def _party(name: str, state_choices: dict[str, str]) -> list[Column]:
    return [
        Column("code", "Código", required=True, also=("cod",)), Column(name, "Nome", required=True, also=("designacao", "razao social")),
        Column("nif", "NIF", also=("contribuinte",)), Column("address", "Morada", also=("endereco",)), Column("city", "Cidade", also=("localidade",)),
        Column("country", "País", help="Código de 2 letras. Vazio: AO"), Column("email", "Email", also=("e-mail", "correio electronico")),
        Column("phone", "Telefone", also=("telemovel", "contacto")), Column("currency", "Moeda", help="AOA, USD, EUR... Vazio: AOA"),
        Column("payment_terms_days", "Prazo de pagamento", "integer", also=("prazo", "dias de pagamento"), help="Em dias"),
        Column("status", "Estado", "choice", choices=state_choices),
    ]


@dataclass
class Dataset:
    title: str
    columns: list[Column]
    schema: type[BaseModel] | None = None
    model: type | None = None
    label: str = ""


DATASETS: dict[str, Dataset] = {
    "customers": Dataset("Clientes", [
        *_party("name", STATES), Column("credit_limit", "Limite de crédito", "number", also=("plafond",)),
        Column("price_list_id", "Lista de preços", "ref", ref=PriceList, help="Código da lista"),
        Column("salesperson_id", "Vendedor", "ref", ref=Salesperson, help="Código do vendedor"), Column("notes", "Notas", also=("observacoes",)),
    ], CustomerIn, Customer, "o cliente"),
    "suppliers": Dataset("Fornecedores", _party("legal_name", {k: v for k, v in STATES.items() if v != "blocked"}),
                         SupplierIn, Supplier, "o fornecedor"),
    "items": Dataset("Artigos", [
        Column("code", "Código", required=True, also=("cod", "artigo", "referencia")),
        Column("description", "Descrição", required=True, also=("nome", "designacao")),
        Column("item_type", "Tipo", "choice", choices=ITEM_TYPES, help="Vazio: mercadoria"),
        Column("category_id", "Categoria", "ref", also=("familia",), ref=ItemCategory, help="Código da categoria"),
        Column("unit_id", "Unidade", "ref", True, ref=Unit, help="Código, por exemplo UN ou KG"),
        Column("tax_code_id", "Imposto", "ref", True, also=("iva",), ref=TaxCode, help="Código, por exemplo IVA14 ou ISE"),
        Column("sale_price", "Preço de venda", "number", also=("preco", "pvp", "preco venda"), help="Sem imposto"),
        Column("barcode", "Código de barras", also=("ean",)), Column("manufacturer_ref", "Referência do fabricante"),
        Column("tracking", "Gestão", "choice", also=("rastreio",), choices=TRACKING, help="Vazio: não"),
        Column("expiry_control", "Controla validade", "bool"), Column("status", "Estado", "choice", choices=STATES),
    ], ItemIn, Item, "o artigo"),
    "locations": Dataset("Localizações", [
        Column("warehouse_id", "Armazém", "ref", True, ref=Warehouse, help="Código do armazém"),
        Column("code", "Código", required=True, also=("localizacao",)), Column("name", "Nome", also=("descricao",)),
        Column("status", "Estado", "choice", choices={k: v for k, v in STATES.items() if v != "blocked"}),
    ], LocationIn, StorageLocation, "a localização"),
    "opening-stock": Dataset("Stock inicial", [
        Column("warehouse_id", "Armazém", "ref", True, ref=Warehouse, help="Código do armazém"),
        Column("item_id", "Artigo", "ref", True, also=("codigo", "codigo do artigo"), ref=Item, help="Código do artigo"),
        Column("quantity", "Quantidade", "number", True, also=("qtd", "stock", "existencia")),
        Column("unit_cost", "Custo unitário", "number", True, also=("custo", "pcm", "preco de custo")),
        Column("lot", "Lote", also=("numero de serie", "serie"), help="Obrigatório nos artigos por lote ou série; uma linha para cada"),
        Column("expiry_date", "Validade", "date", also=("data de validade",)), Column("location", "Localização", help="Código da localização"),
    ]),
}


# ---------------------------------------------------------------------------
# Leitura do ficheiro
# ---------------------------------------------------------------------------
def _error(message: str) -> AppError:
    return AppError("imports.format", message, 422, "file")


def _rows(content: bytes) -> list[list[str]]:
    if content.startswith(b"\xd0\xcf\x11\xe0"):
        raise _error("O formato Excel antigo (.xls) não é aceite: guarde o ficheiro como .xlsx ou CSV.")
    if not content.startswith(b"PK"):
        text = _decode(content)
        head = "\n".join(text.splitlines()[:5])
        return [row for _, row in zip(range(MAX_ROWS + 50), csv.reader(io.StringIO(text), delimiter=max(";\t,", key=head.count)))]
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(f.file_size for f in archive.infolist()) > MAX_EXCEL_BYTES:
                raise _error("O ficheiro Excel é demasiado grande: divida-o.")
        book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        sheet = next(s for s in book.worksheets if s.sheet_state == "visible")
        sheet.reset_dimensions()
        rows = []
        for row in sheet.iter_rows(max_col=60, values_only=True):
            rows.append(["sim" if v is True else "não" if v is False else _excel_cell(v) for v in row])
            if len(rows) > MAX_ROWS + 50:
                break
        book.close()
        return rows
    except AppError:
        raise
    except Exception:  # noqa: BLE001 — ficheiro estragado, protegido ou que não é Excel
        raise _error("Não consegui abrir o ficheiro Excel. Confirme que é um .xlsx sem palavra-passe.") from None


def _title(text: str) -> str:
    return _normalise(text.replace("*", ""))


def _header(dataset: Dataset, row: list[str]) -> dict[int, Column]:
    names = {_title(n): c for c in dataset.columns for n in (c.label, c.field, *c.also)}
    found: dict[int, Column] = {}
    for i, cell in enumerate(row):
        if not cell.strip():
            continue
        column = names.get(_title(cell))
        if column is None:
            raise _error(f"Coluna desconhecida: «{cell.strip()}». Use os títulos do modelo ou apague a coluna.")
        if column in found.values():
            raise _error(f"A coluna «{column.label}» aparece duas vezes.")
        found[i] = column
    missing = [c.label for c in dataset.columns if c.required and c not in found.values()]
    if missing:
        raise _error(f"Faltam colunas obrigatórias: {', '.join(missing)}.")
    return found


def _decimal(raw: str) -> Decimal:
    """Número escrito como texto. `1.234` tanto pode ser mil como um: recusa-se."""
    if isinstance(raw, _Number):
        return Decimal(raw)
    value = re.sub(r"[\s\u00a0\u202f]|(?i:aoa|kz)", "", raw)
    seps = re.findall(r"[.,]", value)
    if len(set(seps)) == 2:
        last = seps[-1]
        if seps.count(last) > 1:
            raise ValueError("número inválido")
        value = value.replace("." if last == "," else ",", "").replace(last, ".")
    elif len(seps) == 1:
        if re.fullmatch(r"-?[1-9]\d{0,2}[.,]\d{3}", value):
            raise ValueError("não se percebe se o separador é de milhares ou decimal: escreva sem separador de milhares")
        value = value.replace(",", ".")
    elif seps:
        if not re.fullmatch(r"-?\d{1,3}([.,]\d{3})+", value):
            raise ValueError("número inválido")
        value = re.sub(r"[.,]", "", value)
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError("número inválido") from None
    if not number.is_finite():
        raise ValueError("número inválido")
    return number


def _day(raw: str) -> date:
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError("data inválida: use dia/mês/ano")


def _value(column: Column, raw: str, refs: dict):
    if column.kind == "number":
        return _decimal(raw)
    if column.kind == "integer":
        number = _decimal(raw)
        if number != number.to_integral_value():
            raise ValueError("tem de ser um número inteiro")
        return int(number)
    if column.kind == "date":
        return _day(raw)
    if column.kind == "bool":
        word = _title(raw)
        if word not in ("sim", "s", "1", "nao", "n", "0"):
            raise ValueError("escreva sim ou não")
        return word in ("sim", "s", "1")
    if column.kind == "choice":
        word = _title(raw)
        if word in column.choices.values():
            return word
        if word not in column.choices:
            raise ValueError(f"valor não aceite. Use: {', '.join(dict.fromkeys(column.choices))}")
        return column.choices[word]
    if column.kind == "ref":
        found = refs[column.ref].get(raw)
        if found is None:
            raise ValueError(f"não existe o código {raw}")
        if found[1] != "active":
            raise ValueError(f"o código {raw} não está activo")
        return found[0]
    return str(raw)


# ---------------------------------------------------------------------------
# Mensagens de validação em português
# ---------------------------------------------------------------------------
def _explain(error: dict) -> str:
    kind, ctx = error["type"], error.get("ctx", {})
    texts = {
        "string_too_long": "tem mais de {max_length} caracteres", "string_too_short": "tem menos de {min_length} caracteres",
        "string_pattern_mismatch": "tem caracteres que não se aceitam aqui", "missing": "é obrigatório",
        "greater_than_equal": "não pode ser inferior a {ge}", "greater_than": "tem de ser superior a {gt}",
        "less_than_equal": "não pode ser superior a {le}", "decimal_max_places": "tem mais de {decimal_places} casas decimais",
        "decimal_max_digits": "é um número demasiado grande", "decimal_whole_digits": "é um número demasiado grande",
    }
    if kind in texts:
        return texts[kind].format(**ctx)
    return "não é um email válido" if error["loc"] and error["loc"][-1] == "email" else error["msg"]


# ---------------------------------------------------------------------------
# Importação
# ---------------------------------------------------------------------------
class _Report:
    def __init__(self) -> None:
        self.errors: list[dict] = []
        self.count = 0

    def add(self, row: int, message: str, column: str | None = None) -> None:
        self.count += 1
        if len(self.errors) < MAX_ERRORS:
            self.errors.append({"row": row, "column": column, "message": message})


def _load_refs(db: Session, company_id: str, dataset: Dataset) -> dict:
    return {c.ref: {code: (rid, status) for code, rid, status in db.execute(
        select(c.ref.code, c.ref.id, c.ref.status).where(c.ref.company_id == company_id))} for c in dataset.columns if c.ref}


def run(db: Session, ctx: CompanyContext, name: str, filename: str, content: bytes, *, dry_run: bool, update: bool) -> dict:
    """Importa o ficheiro. Quem chama grava ou desfaz: grava-se só com `saved` verdadeiro."""
    dataset, report = DATASETS[name], _Report()
    rows = _rows(content)
    start = next((i for i, row in enumerate(rows) if any(c.strip() for c in row)), None)
    if start is None:
        raise _error("O ficheiro está vazio.")
    columns = _header(dataset, rows[start])
    refs = _load_refs(db, ctx.company.id, dataset)
    parsed: list[tuple[int, dict]] = []
    total = 0
    for n, row in enumerate(rows[start + 1:], start + 2):
        cells = {c: row[i] if isinstance(row[i], _Number) else row[i].strip() for i, c in columns.items() if i < len(row)}
        if not any(row[i].strip() for i in range(len(row))):
            continue
        total += 1
        if total > MAX_ROWS:
            raise _error(f"O ficheiro tem mais de {MAX_ROWS} linhas: divida-o.")
        extra = [c for i, c in enumerate(row) if i not in columns and c.strip()]
        if extra:
            report.add(n, f"há dados numa coluna sem título: «{extra[0][:50]}»")
        values, bad = {}, bool(extra)
        for column in columns.values():
            raw = cells.get(column, "")
            if not raw:
                if column.required:
                    report.add(n, "é obrigatório", column.label)
                    bad = True
                continue
            try:
                values[column.field] = _value(column, raw, refs)
            except ValueError as exc:
                report.add(n, str(exc), column.label)
                bad = True
        if not bad:
            parsed.append((n, values))
    if not total:
        raise _error("O ficheiro só tem os títulos das colunas.")
    result = {"created": 0, "updated": 0, "unchanged": 0, "movement_ids": []}
    if name == "opening-stock":
        _stock(db, ctx, dataset, parsed, report, result, filename)
    else:
        _records(db, ctx, dataset, parsed, report, result, update)
    saved = not dry_run and not report.count
    return {"dataset": name, "dry_run": dry_run, "saved": saved, "rows": total, **result,
            "error_count": report.count, "errors": sorted(report.errors, key=lambda e: e["row"])}


def _labels(dataset: Dataset) -> dict[str, str]:
    return {c.field: c.label for c in dataset.columns}


def _records(db: Session, ctx: CompanyContext, dataset: Dataset, parsed, report: _Report, result: dict, update: bool) -> None:
    model, labels = dataset.model, _labels(dataset)
    in_warehouse = model is StorageLocation  # o código da localização só é único dentro do armazém

    def key(values):
        return (values["warehouse_id"], values["code"]) if in_warehouse else values["code"]

    existing = {(o.warehouse_id, o.code) if in_warehouse else o.code: o
                for o in db.scalars(select(model).where(model.company_id == ctx.company.id))}
    seen: dict = {}
    for n, values in parsed:
        if key(values) in seen:
            report.add(n, f"repetido: já está na linha {seen[key(values)]}", labels["code"])
            continue
        seen[key(values)] = n
        current = existing.get(key(values))
        if current is not None and not update:
            report.add(n, f"já existe {dataset.label} {values['code']}", labels["code"])
            continue
        # num registo que já existe, as células vazias ficam como estavam
        base = {f: getattr(current, f) for f in dataset.schema.model_fields if hasattr(current, f)} if current else {}
        base = {f: v for f, v in base.items() if f not in ("contacts", "addresses")}
        try:
            data = dataset.schema(**{**base, **values})
        except ValidationError as exc:
            for e in exc.errors():
                report.add(n, _explain(e), labels.get(str(e["loc"][0])) if e["loc"] else None)
            continue
        final = data.model_dump(exclude={"contacts", "addresses"})
        try:
            if model is StorageLocation:
                if current is None or any(getattr(current, f) != v for f, v in final.items()):
                    locations.save(db, ctx, current, data)
                    result["updated" if current else "created"] += 1
                else:
                    result["unchanged"] += 1
                continue
            if current is None:
                if model is Item:
                    lots.check_item_config(db, None, final)
                current = model(**final, tenant_id=ctx.company.tenant_id, company_id=ctx.company.id,
                                created_by=ctx.user.id, updated_by=ctx.user.id)
                db.add(current)
                db.flush()
                action, changes = "create", {**data.model_dump(mode="json", exclude={"contacts", "addresses"}), "import": True}
                result["created"] += 1
            else:
                changed = {f: v for f, v in final.items() if getattr(current, f) != v}
                if not changed:
                    result["unchanged"] += 1
                    continue
                if model is Item:
                    if "item_type" in changed:
                        report.add(n, "o tipo de um artigo que já existe não se muda", labels["item_type"])
                        continue
                    lots.check_item_config(db, current, changed)
                action, changes = "update", audit.diff({f: getattr(current, f) for f in changed}, changed)
                for f, v in changed.items():
                    setattr(current, f, v)
                current.updated_by = ctx.user.id
                result["updated"] += 1
            audit.record(db, action=action, entity=ENTITIES[model], entity_id=current.id, tenant_id=ctx.company.tenant_id,
                         company_id=ctx.company.id, user_id=ctx.user.id, changes=changes)
        except AppError as exc:
            report.add(n, exc.message, labels.get(exc.field or ""))


ENTITIES = {Customer: "customer", Supplier: "supplier", Item: "item"}


def _stock(db: Session, ctx: CompanyContext, dataset: Dataset, parsed, report: _Report, result: dict, filename: str) -> None:
    """Cria um acerto de entrada em rascunho por armazém: o stock só muda quando alguém o confirmar."""
    labels = _labels(dataset)
    by_warehouse: dict[str, list[tuple[int, dict]]] = {}
    seen: dict = {}
    for n, v in parsed:
        same = (v["warehouse_id"], v["item_id"], v.get("lot"), v.get("location"))
        if same in seen:
            report.add(n, f"repetido: o mesmo artigo já está na linha {seen[same]}", labels["item_id"])
            continue
        seen[same] = n
        if v.get("expiry_date") and not v.get("lot"):
            report.add(n, "a validade precisa de um lote", labels["expiry_date"])
            continue
        by_warehouse.setdefault(v["warehouse_id"], []).append((n, v))
    for warehouse_id, group in by_warehouse.items():
        good = []
        for n, v in group:  # linha a linha, para mostrar todos os erros de uma vez
            line = {"item_id": v["item_id"], "quantity": v["quantity"], "unit_cost": v["unit_cost"]}
            if v.get("lot"):
                line["lots"] = [{"code": v["lot"], "quantity": v["quantity"], "expiry_date": v.get("expiry_date")}]
            if v.get("location"):
                line["locations"] = [{"code": v["location"], "quantity": v["quantity"]}]
            try:
                data = MovementIn(movement_type="adjustment_in", warehouse_id=warehouse_id, lines=[line])
                inventory.check_line(db, ctx, warehouse_id, data.lines[0], 1, 0)
                good.append(line)
            except ValidationError as exc:
                # a quantidade repete-se no lote e na localização: basta o erro da linha
                own = [e for e in exc.errors() if not (e["loc"][-1] == "quantity" and {"lots", "locations"} & set(e["loc"]))]
                for text, where in dict.fromkeys((_explain(e), _stock_label(labels, e["loc"])) for e in own):
                    report.add(n, text, where)
            except AppError as exc:
                report.add(n, exc.message, _stock_label(labels, (exc.field or "").split(".")))
        if good and not report.count:
            mov = inventory.create_movement(db, ctx, MovementIn(
                movement_type="adjustment_in", warehouse_id=warehouse_id, lines=good, reason=f"Stock inicial: {filename}"[:300]))
            result["movement_ids"].append(mov.id)
            result["created"] += len(good)


def _stock_label(labels: dict[str, str], loc) -> str | None:
    path = [str(p) for p in loc]
    if "lots" in path:
        return labels["expiry_date"] if "expiry_date" in path else labels["lot"]
    if "locations" in path:
        return labels["location"]
    return next((labels[p] for p in path if p in labels), None)


# ---------------------------------------------------------------------------
# Modelo para preencher
# ---------------------------------------------------------------------------
def template(name: str) -> bytes:
    dataset = DATASETS[name]
    book = Workbook()
    sheet = book.active
    sheet.title = dataset.title
    guide = book.create_sheet("Ajuda")
    guide.append(["Coluna", "Obrigatória", "O que escrever"])
    for i, c in enumerate(dataset.columns, 1):
        letter = get_column_letter(i)
        sheet.cell(1, i, c.label + ("*" if c.required else "")).font = Font(bold=True)
        sheet.column_dimensions[letter].width = max(14, len(c.label) + 4)
        if c.kind in ("text", "ref"):  # como texto: o Excel tirava os zeros à esquerda de códigos, NIF e telefones
            sheet.column_dimensions[letter].number_format = "@"
        words = c.help
        if c.choices:
            words = f"{' | '.join(dict.fromkeys(c.choices))}. {words}".strip()
        elif c.kind == "bool":
            words = "sim ou não"
        elif c.kind == "date":
            words = "dia/mês/ano"
        guide.append([c.label, "sim" if c.required else "não", words])
    for cell in guide[1]:
        cell.font = Font(bold=True)
    for letter, width in (("A", 26), ("B", 13), ("C", 80)):
        guide.column_dimensions[letter].width = width
    sheet.freeze_panes = "A2"
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


PERMISSIONS: dict[str, str] = {
    "customers": "masterdata.customers.write", "suppliers": "purchasing.suppliers.write", "items": "masterdata.items.write",
    "locations": "inventory.warehouses.write", "opening-stock": "inventory.movements.write",
}
