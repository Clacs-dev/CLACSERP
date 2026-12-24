"""Importação de clientes, fornecedores, artigos, localizações e stock inicial por Excel e CSV."""

import io
from datetime import date
from decimal import Decimal

import pytest
from openpyxl import Workbook, load_workbook

from app.core.clock import today
from app.services import imports
from app.services.statement_parser import _Number
from tests.conftest import PASSWORD, login
from tests.test_inventory import _balance, api, setup  # noqa: F401

D = Decimal


def book(*rows):
    wb = Workbook()
    for r in rows:
        wb.active.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def send(api, name, content, query="", filename="dados.xlsx", headers=None):  # noqa: F811
    return api.c.post(f"/api/v1/imports/{name}{query}", headers=headers or api.h, files={"file": (filename, content)})


SAVE = "?dry_run=false"
CLIENTS = book(["Código*", "Nome*", "NIF", "Telefone", "Prazo de pagamento", "Limite de crédito", "Estado"],
               ["C100", "Loja Azul", 5417000001, "0923", 30, 1500.5, "activo"], [], [200, "Loja Verde", None, None, None, None, None])


def test_check_first_then_save(api, setup):  # noqa: F811
    r = send(api, "customers", CLIENTS)
    assert r.status_code == 200, r.text
    assert (r.json()["saved"], r.json()["created"], r.json()["rows"]) == (False, 2, 2)
    assert api.ok("get", "/customers?q=Loja")["total"] == 0  # só verificou
    assert send(api, "customers", CLIENTS, SAVE).json()["saved"] is True
    found = {c["code"]: api.ok("get", f"/customers/{c['id']}") for c in api.ok("get", "/customers?q=Loja")["items"]}
    assert found["C100"]["nif"] == "5417000001" and found["C100"]["phone"] == "0923"
    assert D(found["C100"]["credit_limit"]) == D("1500.50") and found["C100"]["payment_terms_days"] == 30
    assert found["200"]["currency"] == "AOA"

    again = send(api, "customers", CLIENTS, SAVE)
    assert again.status_code == 422 and [e["row"] for e in again.json()["errors"]] == [2, 4]
    change = book(["codigo", "nome", "nif", "cidade"], ["C100", "Loja Azul, Lda", None, "Luanda"], ["200", "Loja Verde", None, None])
    done = send(api, "customers", change, SAVE + "&update=true").json()
    assert (done["created"], done["updated"], done["unchanged"]) == (0, 1, 1)
    after = api.ok("get", f"/customers/{found['C100']['id']}")
    assert (after["name"], after["city"], after["nif"]) == ("Loja Azul, Lda", "Luanda", "5417000001")  # vazio não apaga


def test_one_bad_row_stops_everything(api, setup):  # noqa: F811
    content = book(["Código", "Descrição", "Unidade", "Imposto", "Preço de venda", "Gestão", "Tipo"],
                   ["P1", "Bom", "UN", "IVA14", 10, None, None], ["P2", "Sem unidade", None, "IVA14", 10, None, None],
                   ["P3", "Imposto errado", "UN", "XPTO", "abc", None, None], ["P1", "Repetido", "UN", "IVA14", 1, None, None],
                   ["P4", "Serviço com lote", "UN", "IVA14", 1, "lote", "serviço"], ["P 5", "x" * 201, "UN", "IVA14", -1, None, "móvel"])
    r = send(api, "items", content, SAVE)
    assert r.status_code == 422 and not r.json()["saved"]
    errors = {(e["row"], e["column"]) for e in r.json()["errors"]}
    assert errors == {(3, "Unidade"), (4, "Imposto"), (4, "Preço de venda"), (5, "Código"), (6, "Gestão"), (7, "Tipo")}
    assert api.ok("get", "/items?q=P1")["total"] == 0
    bad = send(api, "items", book(["Código", "Descrição", "Unidade", "Imposto", "Preço de venda"], ["P 5", "x" * 201, "UN", "IVA14", -1]))
    assert {(e["column"], e["message"].split()[0]) for e in bad.json()["errors"]} == {
        ("Código", "tem"), ("Descrição", "tem"), ("Preço de venda", "não")}


def test_items_from_portuguese_csv(api, setup):  # noqa: F811
    text = "Código;Descrição;Unidade;Imposto;Preço de venda;Gestão;Controla validade\nM1;Leite;UN;IVA14;1.250,50;lote;sim\n"
    r = send(api, "items", text.encode("cp1252"), SAVE, "artigos.csv")
    assert r.status_code == 200, r.text
    item = api.ok("get", "/items?q=M1")["items"][0]
    assert (item["description"], D(item["sale_price"]), item["tracking"], item["expiry_control"]) == ("Leite", D("1250.50"), "lot", True)
    r = send(api, "items", book(["codigo", "descricao", "unidade", "imposto", "tipo"], ["M1", "Leite", "UN", "IVA14", "consumível"]), "?update=true")
    assert r.json()["errors"][0]["column"] == "Tipo"


def test_opening_stock_waits_for_confirmation(api, setup):  # noqa: F811
    assert send(api, "locations", book(["Armazém", "Código"], ["PRINCIPAL", "A1"]), SAVE).json()["created"] == 1
    assert send(api, "locations", book(["Armazém", "Código"], ["PRINCIPAL", "A1"]), "?update=true").json()["unchanged"] == 1
    head = ["Armazém", "Artigo", "Quantidade", "Custo unitário", "Lote", "Validade", "Localização"]
    r = send(api, "opening-stock", book(head, ["PRINCIPAL", "A001", 10, 600, None, None, "A1"]), SAVE)
    assert r.status_code == 200, r.text
    assert _balance(api, setup) is None
    api.ok("post", f"/inventory/movements/{r.json()['movement_ids'][0]}/confirm")
    assert D(_balance(api, setup)["quantity"]) == 10
    assert [x["location_code"] for x in api.ok("get", "/inventory/locations/stock")] == ["A1"]

    send(api, "items", b"codigo;descricao;unidade;imposto;gestao;controla validade\nM1;Leite;UN;IVA14;lote;sim\n", SAVE, "a.csv")
    bad = send(api, "opening-stock", book(head, ["PRINCIPAL", "M1", 5, 1, None, None, None], ["PRINCIPAL", "M1", 5, 1, "L1", None, None],
                                          ["PRINCIPAL", "S001", 5, 1, None, None, None], ["PRINCIPAL", "A001", 0, 1, None, None, "Z9"],
                                          ["PRINCIPAL", "A001", 1, 1, None, date(2030, 1, 1), None],
                                          ["PRINCIPAL", "M1", 5, 1, "L2", date(today().year + 1, 1, 1), None]), SAVE)
    assert [(e["row"], e["column"]) for e in bad.json()["errors"]] == [
        (2, "Lote"), (3, "Lote"), (4, "Artigo"), (5, "Quantidade"), (6, "Validade")]
    assert bad.json()["movement_ids"] == [] and api.ok("get", "/inventory/movements?status=draft")["total"] == 0


@pytest.mark.parametrize(("content", "message"), [
    (book(["Código", "Nome", "Cor"], ["1", "a", "b"]), "Cor"), (book(["Código"], ["1"]), "Nome"),
    (book(["Código", "Nome", "Cod."], ["1", "a", "2"]), "duas vezes"), (book(["Código", "Nome"]), "só tem"),
    (book(), "vazio"), (b"PK\x03\x04estragado", "abrir"), (b"\xd0\xcf\x11\xe0antigo", ".xls"),
])
def test_unusable_files(api, setup, content, message):  # noqa: F811
    r = send(api, "customers", content)
    assert r.status_code == 422 and r.json()["error"]["code"] == "imports.format" and message in r.json()["error"]["message"]


@pytest.mark.parametrize(("raw", "expected"), [
    ("1.250,50", "1250.50"), ("1,250.50", "1250.50"), ("12,5", "12.5"), ("0,125", "0.125"), ("1.250.000", "1250000"),
    ("2 500 Kz", "2500"), (_Number("1.234"), "1.234"), ("1.250", None), ("1,2,3", None), ("NaN", None), ("dez", None)])
def test_text_numbers(raw, expected):
    if expected is None:
        with pytest.raises(ValueError):
            imports._decimal(raw)
    else:
        assert imports._decimal(raw) == D(expected)


def test_templates_and_permissions(client, api, setup):  # noqa: F811
    for name, dataset in imports.DATASETS.items():
        r = api.get(f"/imports/{name}/template")
        assert r.status_code == 200
        sheet = load_workbook(io.BytesIO(r.content)).worksheets[0]
        titles = [c.value for c in sheet[1]]
        assert len(imports._header(dataset, titles)) == len(dataset.columns)  # o modelo lê-se a si próprio
        assert sheet.column_dimensions["A"].number_format == "@"
    role = next(r["id"] for r in api.ok("get", "/roles") if r["code"] == "warehouse")
    user = api.ok("post", "/users", {"email": "arm@example.com", "full_name": "Arm", "password": PASSWORD}, 201)
    api.ok("post", f"/users/{user['id']}/assignments", {"company_id": api.h["X-Company-Id"], "role_id": role}, 201)
    h = {**login(client, "arm@example.com"), "X-Company-Id": api.h["X-Company-Id"]}
    assert send(api, "customers", CLIENTS, headers=h).status_code == 403
    r = send(api, "opening-stock", book(["Armazém", "Artigo", "Quantidade", "Custo"], ["PRINCIPAL", "A001", 1, 1]), headers=h)
    assert r.status_code == 200 and r.json()["created"] == 1
