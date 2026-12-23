from decimal import Decimal

import pytest

from app.core.clock import today
from tests.conftest import login

YEAR = today().year
MONTH_CODE = f"{YEAR}-{today().month:02d}"
D = Decimal


class Api:
    def __init__(self, client, headers):
        self.c, self.h = client, headers

    def get(self, url):
        return self.c.get(f"/api/v1{url}", headers=self.h)

    def post(self, url, json=None):
        return self.c.post(f"/api/v1{url}", json=json, headers=self.h)

    def put(self, url, json=None):
        return self.c.put(f"/api/v1{url}", json=json, headers=self.h)

    def ok(self, method, url, json=None, code=None):
        r = self.get(url) if method == "get" else getattr(self, method)(url, json)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


@pytest.fixture()
def book(api):
    accounts = {a["code"]: a["id"] for a in api.ok("get", "/accounting/accounts")}
    journals = {j["code"]: j["id"] for j in api.ok("get", "/accounting/journals")}
    periods = api.ok("get", "/accounting/periods")
    return {"accounts": accounts, "journals": journals, "periods": periods}


def _tb(api):
    return {r["account_code"]: r for r in api.ok("get", f"/accounting/trial-balance")}


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
def test_defaults_seeded(api, book):
    assert {"11", "12", "31", "32", "3431", "3432", "61", "71"} <= set(book["accounts"])
    assert {"VD", "CP", "TZ", "OD"} <= set(book["journals"])
    assert sum(1 for p in book["periods"] if p["fiscal_year_id"]) == 12
    assert any(p["code"] == MONTH_CODE and p["status"] == "open" for p in book["periods"])
    assert api.ok("get", "/accounting/mapping") is not None


# ---------------------------------------------------------------------------
# Lançamentos manuais
# ---------------------------------------------------------------------------
def test_manual_entry_post_and_trial_balance(api, book):
    a = book["accounts"]
    entry = api.ok("post", "/accounting/entries", {"journal_id": book["journals"]["OD"], "description": "Teste",
        "lines": [{"account_id": a["12"], "debit": "1000"}, {"account_id": a["71"], "credit": "1000"}]}, 201)
    assert entry["status"] == "draft"
    posted = api.ok("post", f"/accounting/entries/{entry['id']}/post")
    assert posted["status"] == "posted" and posted["doc_number"] == f"LC A{YEAR}/1"
    tb = _tb(api)
    assert D(tb["12"]["debit"]) == 1000 and D(tb["71"]["credit"]) == 1000


def test_unbalanced_entry_rejected(api, book):
    a = book["accounts"]
    r = api.post("/accounting/entries", {"journal_id": book["journals"]["OD"],
        "lines": [{"account_id": a["12"], "debit": "1000"}, {"account_id": a["71"], "credit": "500"}]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "accounting.unbalanced"


def test_cannot_post_in_closed_period(api, book):
    a = book["accounts"]
    period = next(p for p in book["periods"] if p["code"] == MONTH_CODE)
    api.ok("post", f"/accounting/periods/{period['id']}/close")
    entry = api.ok("post", "/accounting/entries", {"journal_id": book["journals"]["OD"],
        "lines": [{"account_id": a["12"], "debit": "100"}, {"account_id": a["71"], "credit": "100"}]}, 201)
    r = api.post(f"/accounting/entries/{entry['id']}/post")
    assert r.status_code == 409 and r.json()["error"]["code"] == "accounting.period_closed"


# ---------------------------------------------------------------------------
# Lançamentos automáticos a partir das facturas
# ---------------------------------------------------------------------------
def test_sync_posts_sales_invoice(api, book):
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    goods = api.ok("post", "/items", {"code": "A001", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"}, 201)
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um", "payment_terms_days": 30}, 201)
    ft = api.ok("post", "/series", {"doc_type": "FT", "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
    doc = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": ft, "customer_id": customer["id"],
                 "lines": [{"item_id": goods["id"], "quantity": "10", "unit_price": "1000"}]}, 201)
    api.ok("post", f"/sales/documents/{doc['id']}/issue")

    assert api.ok("post", "/accounting/sync")["posted"] == 1
    tb = _tb(api)
    assert D(tb["31"]["debit"]) == D("11400") and D(tb["71"]["credit"]) == D("10000") and D(tb["3431"]["credit"]) == D("1400")
    # idempotente: não volta a lançar
    assert api.ok("post", "/accounting/sync")["posted"] == 0


def test_sync_posts_receipt_to_cash_or_bank(api, book):
    # factura + recebimento numa conta de banco de tesouraria -> lançamentos de venda e de recebimento
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    goods = api.ok("post", "/items", {"code": "A001", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"}, 201)
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um"}, 201)
    ft = api.ok("post", "/series", {"doc_type": "FT", "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
    doc = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": ft, "customer_id": customer["id"],
                 "lines": [{"item_id": goods["id"], "quantity": "10", "unit_price": "1000"}]}, 201)
    api.ok("post", f"/sales/documents/{doc['id']}/issue")
    item = api.ok("get", f"/accounts/open-items?kind=receivable&party_id={customer['id']}")["items"][0]
    banco = api.ok("post", "/treasury/accounts", {"code": "BANCO", "name": "Banco", "account_type": "bank"}, 201)["id"]
    api.ok("post", "/accounts/receipts", {"party_id": customer["id"], "amount": "11400.00", "account_id": banco,
           "allocations": [{"open_item_id": item["id"], "amount": "11400.00"}]}, 201)

    assert api.ok("post", "/accounting/sync")["posted"] == 2   # factura + recebimento
    tb = _tb(api)
    # banco (12) debitado pelo recebimento; clientes (31) fica saldado (débito factura = crédito recebimento)
    assert D(tb["12"]["debit"]) == D("11400") and D(tb["31"]["balance"]) == 0


# ---------------------------------------------------------------------------
# Extracto (razão) por conta
# ---------------------------------------------------------------------------
def test_account_ledger_running_balance(api, book):
    a, day = book["accounts"], today().isoformat()

    def post(debit, credit, amount, description, on=day):
        entry = api.ok("post", "/accounting/entries", {
            "journal_id": book["journals"]["OD"], "entry_date": on, "description": description,
            "lines": [{"account_id": a[debit], "debit": amount}, {"account_id": a[credit], "credit": amount}]}, 201)
        return api.ok("post", f"/accounting/entries/{entry['id']}/post")

    first = f"{YEAR}-01-01"
    post("12", "71", "1000", "Venda antiga", first)
    post("12", "71", "500", "Venda")
    paid = post("61", "12", "200", "Compra")
    draft = {"journal_id": book["journals"]["OD"], "lines": [
        {"account_id": a["12"], "debit": "9"}, {"account_id": a["71"], "credit": "9"}]}
    api.ok("post", "/accounting/entries", draft, 201)  # um rascunho não conta

    whole = api.ok("get", f"/accounting/accounts/{a['12']}/ledger")
    assert whole["date_from"] == first and D(whole["opening_balance"]) == 0
    assert [D(ln["balance"]) for ln in whole["lines"]] == [D(1000), D(1500), D(1300)]
    assert whole["lines"][-1]["doc_number"] == paid["doc_number"] and whole["lines"][-1]["description"] == "Compra"
    assert D(whole["closing_balance"]) == D(_tb(api)["12"]["balance"])  # bate com o balancete

    if day != first:
        part = api.ok("get", f"/accounting/accounts/{a['12']}/ledger?date_from={day}")
        assert (D(part["opening_balance"]), len(part["lines"]), D(part["closing_balance"])) == (D(1000), 2, D(1300))
        assert (D(part["total_debit"]), D(part["total_credit"])) == (D(500), D(200))
        # no ano seguinte o saldo do banco transita; o das vendas recomeça do zero
    bank, sales = (api.ok("get", f"/accounting/accounts/{a[c]}/ledger?date_from={YEAR + 1}-01-01&date_to={YEAR + 1}-12-31")
                   for c in ("12", "71"))
    assert D(bank["opening_balance"]) == D(1300) and D(sales["opening_balance"]) == 0
    assert api.get(f"/accounting/accounts/{a['12']}/ledger?date_from={YEAR}-02-01&date_to={YEAR}-01-01").status_code == 422


def test_group_account_ledger_includes_children(api, book):
    group = api.ok("post", "/accounting/accounts", {"code": "1", "name": "Disponibilidades", "nature": "asset",
                                                   "is_postable": False}, 201)
    a = book["accounts"]
    entry = api.ok("post", "/accounting/entries", {"journal_id": book["journals"]["OD"], "lines": [
        {"account_id": a["11"], "debit": "300"}, {"account_id": a["12"], "debit": "700"},
        {"account_id": a["71"], "credit": "1000"}]}, 201)
    api.ok("post", f"/accounting/entries/{entry['id']}/post")
    ledger = api.ok("get", f"/accounting/accounts/{group['id']}/ledger")
    assert {ln["account_code"] for ln in ledger["lines"]} == {"11", "12"} and D(ledger["closing_balance"]) == D(1000)
