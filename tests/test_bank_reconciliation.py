"""Importação de extractos e reconciliação bancária (doc. mestre §6.4, §17.3 cenário 4)."""

from datetime import date
from decimal import Decimal

import pytest

from app.core.errors import AppError
from app.services import reconciliation
from app.services.statement_parser import parse_statement
from tests.conftest import PASSWORD, login
from tests.test_concurrency import _conflict, interleave
from tests.test_treasury import Api, _account, _balance, api  # noqa: F401 — fixture partilhada

D = Decimal
HEAD = "Data;Descrição;Referência;Valor;Saldo\n"


def _code(response, status, code):
    assert response.status_code == status and response.json()["error"]["code"] == code, response.text


def _import(api, account, text, name="extracto.csv", **form):  # noqa: F811
    return api.c.post("/api/v1/treasury/bank-statements", headers=api.h,
                      data={"account_id": account["id"], **form}, files={"file": (name, text.encode("utf-8"))})


def _mov(api, account, direction, amount, day, reference=None):  # noqa: F811
    mov = api.ok("post", "/treasury/movements", {
        "account_id": account["id"], "direction": direction, "amount": amount, "movement_date": day,
        "reference": reference}, 201)
    return api.ok("post", f"/treasury/movements/{mov['id']}/confirm")


@pytest.fixture()
def bank(api):  # noqa: F811
    return _account(api, "BANCO", "bank", "1000")


# ---------------------------------------------------------------------------
# Leitura de ficheiros
# ---------------------------------------------------------------------------
def test_csv_portuguese_format_with_preamble_and_footer():
    text = ("Banco Exemplo\nConta;123\n\nData Mov.;Data Valor;Descritivo;Débito;Crédito;Saldo\n"
            "02/03/2026;02/03/2026;Depósito;;1.500,50;2.500,50\n05/03/2026;05/03/2026;Comissão;-10,25;;2.490,25\n"
            "Saldo final;;;;;2.490,25\n")
    p = parse_statement(text.encode("cp1252"))
    assert [(ln.line_date, ln.amount) for ln in p.lines] == [(date(2026, 3, 2), D("1500.50")), (date(2026, 3, 5), D("-10.25"))]
    assert p.closing_balance == D("2490.25") and p.lines[0].description == "Depósito"


def test_csv_newest_first_and_dot_decimal():
    p = parse_statement(b"Date,Description,Amount,Balance\n2026-03-05,Fee,-10.00,\"1,490.00\"\n2026-03-02,In,500.00,\"1,500.00\"\n")
    assert p.closing_balance == 1490 and p.period_start == date(2026, 3, 2)


@pytest.mark.parametrize("body, code", [
    ("02/03/2026;x;;1.234;", "treasury.statement_decimal"),        # mil duzentos ou um vírgula dois?
    ("02/03/2026;x;;1,50;\n03/03/2026;y;;2.75;", "treasury.statement_format"),
    ("31/02/2026;x;;1,50;", "treasury.statement_format"),
    ("03/15/2026;x;;1,50;", "treasury.statement_format"),          # mês/dia não se adivinha
    ("xx;a;;1,50;\n02/03/2026;x;;1,50;", "treasury.statement_format"),
    ("02/03/2026;x;;abc;", "treasury.statement_format"),
])
def test_csv_doubtful_content_is_refused(body, code):
    with pytest.raises(AppError) as e:
        parse_statement((HEAD + body).encode())
    assert e.value.code == code


def test_csv_decimal_can_be_declared():
    assert parse_statement((HEAD + "02/03/2026;x;;1.234;").encode(), ",").lines[0].amount == 1234


OFX = """OFXHEADER:100

<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><CURDEF>AOA
<BANKTRANLIST><DTSTART>20260301<DTEND>20260331
<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20260302120000<TRNAMT>500.00<FITID>T1<NAME>Cliente A &amp; B<MEMO>RC 77
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20260310<TRNAMT>-20.00<FITID>T2<NAME>Comissao
</BANKTRANLIST><LEDGERBAL><BALAMT>1480.00<DTASOF>20260331</LEDGERBAL></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>
"""


def test_ofx(api, bank):  # noqa: F811
    p = parse_statement(OFX.encode())
    assert [ln.amount for ln in p.lines] == [500, -20] and p.lines[0].description == "Cliente A & B RC 77"
    assert p.closing_balance == 1480 and p.period_end == date(2026, 3, 31) and p.lines[1].external_id == "T2"
    st = _import(api, bank, OFX, "x.ofx")
    assert st.status_code == 201 and D(st.json()["opening_balance"]) == 1000
    _code(_import(api, bank, OFX.replace("AOA", "USD"), "y.ofx"), 422, "treasury.statement_currency")


# ---------------------------------------------------------------------------
# Regras da importação
# ---------------------------------------------------------------------------
def test_import_refuses_duplicates_overlaps_and_gaps(api, bank):  # noqa: F811
    march = HEAD + "02/03/2026;a;;100,00;1100,00\n31/03/2026;b;;50,00;1150,00\n"
    first = _import(api, bank, march)
    assert first.status_code == 201, first.text
    _code(_import(api, bank, march), 409, "treasury.statement_duplicate")
    _code(_import(api, bank, HEAD + "30/03/2026;c;;1,00;1151,00\n01/04/2026;d;;1,00;1152,00\n"), 409, "treasury.statement_overlap")
    _code(_import(api, bank, HEAD + "05/04/2026;c;;1,00;1200,00\n"), 409, "treasury.statement_gap")
    _code(_import(api, bank, "Data;Valor\n05/04/2026;1,00\n"), 422, "treasury.closing_required")
    assert _import(api, bank, "Data;Valor\n31/03/2026;1,00\n", closing_balance="1151").status_code == 201
    # anulado, o ficheiro pode voltar a ser importado
    cash = _account(api, "CAIXA", "cash")
    _code(_import(api, cash, march), 422, "treasury.not_bank")


def test_cancel_releases_movements_and_file(api, bank):  # noqa: F811
    mov = _mov(api, bank, "in", "100", "2026-03-02")
    text = HEAD + "02/03/2026;a;;100,00;1100,00\n"
    st = _import(api, bank, text).json()
    api.ok("post", f"/treasury/bank-statements/{st['id']}/auto-match")
    assert api.ok("get", f"/treasury/movements/{mov['id']}")["status"] == "reconciled"
    api.ok("post", f"/treasury/bank-statements/{st['id']}/cancel", {"reason": "conta errada"})
    assert api.ok("get", f"/treasury/movements/{mov['id']}")["status"] == "confirmed"
    assert _import(api, bank, text).status_code == 201


# ---------------------------------------------------------------------------
# Correspondência
# ---------------------------------------------------------------------------
def test_auto_match_prefers_reference_and_never_guesses(api, bank):  # noqa: F811
    by_ref = _mov(api, bank, "in", "100", "2026-03-20", "RC-2026/15")   # fora da tolerância, mas com referência
    _mov(api, bank, "in", "100", "2026-03-02", "RC-2026/1")             # não é «RC-2026/15»
    unique = _mov(api, bank, "out", "30", "2026-03-04")
    twins = [_mov(api, bank, "out", "7", "2026-03-05") for _ in range(2)]
    st = _import(api, bank, HEAD + "02/03/2026;Transf RC 2026 15;;100,00;1100,00\n05/03/2026;x;;-30,00;1070,00\n"
                                   "05/03/2026;y;;-7,00;1063,00\n").json()
    st = api.ok("post", f"/treasury/bank-statements/{st['id']}/auto-match")
    assert [bool(ln["match_id"]) for ln in st["lines"]] == [True, True, False]
    get = lambda m: api.ok("get", f"/treasury/movements/{m['id']}")  # noqa: E731
    assert get(by_ref)["match_id"] == st["lines"][0]["match_id"]
    assert get(unique)["match_id"] == st["lines"][1]["match_id"]
    assert all(get(t)["status"] == "confirmed" for t in twins)
    _code(api.post(f"/treasury/bank-statements/{st['id']}/validate"), 409, "treasury.lines_pending")


def test_manual_group_match_unmatch_and_guards(api, bank):  # noqa: F811
    a, b = _mov(api, bank, "in", "60", "2026-03-01"), _mov(api, bank, "in", "40", "2026-03-01")
    other = _mov(api, _account(api, "BANCO2", "bank"), "in", "100", "2026-03-01")
    st = _import(api, bank, HEAD + "02/03/2026;Depósito;;100,00;1100,00\n").json()
    url, line = f"/treasury/bank-statements/{st['id']}", st["lines"][0]["id"]
    match = lambda *m: api.post(f"{url}/matches", {"line_ids": [line], "movement_ids": [x["id"] for x in m]})  # noqa: E731
    _code(match(a), 409, "treasury.match_amount")
    _code(match(other), 422, "treasury.wrong_account")
    st = match(a, b).json()
    assert st["pending_lines"] == 0 and D(st["reconciled_balance"]) == 1100
    _code(match(a, b), 409, "treasury.already_matched")
    assert api.ok("post", f"{url}/validate")["status"] == "validated"
    r = api.c.delete(f"/api/v1{url}/matches/{st['lines'][0]['match_id']}", headers=api.h)
    assert r.json()["status"] == "in_progress" and len(r.json()["outstanding_movements"]) == 2
    _code(api.post(f"{url}/close", {}), 409, "treasury.statement_state")  # mudou: tem de validar de novo


def test_difference_needs_reason_and_closed_is_final(api, bank):  # noqa: F811
    st = _import(api, bank, "Data;Valor\n02/03/2026;-15,00\n", closing_balance="900").json()  # a conta começou em 1000
    url = f"/treasury/bank-statements/{st['id']}"
    st = api.ok("post", f"{url}/lines/{st['lines'][0]['id']}/movement", {"category": "fee"}, 201)
    assert _balance(api, bank["id"]) == 985
    st = api.ok("post", f"{url}/validate")
    assert st["status"] == "with_differences" and D(st["difference"]) == -85
    _code(api.post(f"{url}/close", {}), 422, "treasury.reason_required")
    assert api.ok("post", f"{url}/close", {"reason": "Saldo inicial por regularizar"})["status"] == "closed"
    _code(api.post(f"{url}/auto-match"), 409, "treasury.statement_state")
    _code(api.post(f"{url}/cancel", {}), 409, "treasury.statement_state")


def test_same_movement_cannot_be_matched_twice(api, bank, monkeypatch):  # noqa: F811
    mov = _mov(api, bank, "in", "100", "2026-03-31")
    s1 = _import(api, bank, HEAD + "31/03/2026;a;;100,00;1100,00\n").json()
    s2 = _import(api, bank, HEAD + "01/04/2026;b;;100,00;1200,00\n").json()

    def match(st):
        return api.post(f"/treasury/bank-statements/{st['id']}/matches",
                        {"line_ids": [st["lines"][0]["id"]], "movement_ids": [mov["id"]]})

    other = interleave(monkeypatch, reconciliation, "_link", lambda: match(s2))
    _conflict(match(s1))
    assert other[0].status_code == 201
    assert api.ok("get", f"/treasury/bank-statements/{s1['id']}")["pending_lines"] == 1


def test_supplier_payment_with_approval_and_reconciliation(api, client, org_a, bank, session_factory):  # noqa: F811
    """Cenário 4 de aceitação: pagamento a fornecedor, aprovação por outra pessoa e reconciliação."""
    assert api.c.patch("/api/v1/companies/current", json={"payment_approval_limit": "100"}, headers=api.h).status_code == 200
    supplier = api.ok("post", "/purchasing/suppliers", {"code": "F1", "legal_name": "Fornecedor"}, 201)
    pay = api.ok("post", "/accounts/payments", {"party_id": supplier["id"], "amount": "400", "account_id": bank["id"],
                                                "reference": "OP-778"}, 201)
    assert pay["status"] == "pending_approval" and _balance(api, bank["id"]) == 1000
    api.ok("post", "/users", {"email": "gestor@a.example.com", "full_name": "Gestor", "password": PASSWORD,
                              "is_tenant_admin": True}, 201)
    approver = Api(client, {**login(client, "gestor@a.example.com"), "X-Company-Id": org_a["company_id"]})
    approver.ok("post", f"/accounts/payments/{pay['id']}/approve")
    assert _balance(api, bank["id"]) == 600

    day = api.ok("get", f"/treasury/movements?account_id={bank['id']}")["items"][0]["movement_date"]
    st = _import(api, bank, HEAD + f"{day};Pagamento OP 778;;-400,00;600,00\n{day};Comissão;;-5,00;595,00\n").json()
    url = f"/treasury/bank-statements/{st['id']}"
    st = api.ok("post", f"{url}/auto-match")
    assert st["pending_lines"] == 1
    api.ok("post", f"{url}/lines/{st['lines'][1]['id']}/movement", {"category": "fee"}, 201)
    assert api.ok("post", f"{url}/validate")["status"] == "validated"
    st = api.ok("post", f"{url}/close", {})
    assert st["status"] == "closed" and D(st["difference"]) == 0 and st["outstanding_movements"] == []
    assert _balance(api, bank["id"]) == D(st["closing_balance"]) == 595

    from app.models import DomainEvent
    with session_factory() as db:
        assert db.query(DomainEvent).filter_by(event_type="BankStatementReconciled").count() == 1


def test_statement_isolation_between_companies(api, bank, client, org_b):  # noqa: F811
    st = _import(api, bank, HEAD + "02/03/2026;a;;100,00;1100,00\n").json()
    headers = {**login(client, org_b["admin_email"]), "X-Company-Id": org_b["company_id"]}
    assert client.get(f"/api/v1/treasury/bank-statements/{st['id']}", headers=headers).status_code == 404
