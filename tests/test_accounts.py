from decimal import Decimal

import pytest

from app.core.clock import today
from tests.conftest import login

YEAR = today().year
D = Decimal


class Api:
    def __init__(self, client, headers):
        self.c, self.h = client, headers

    def get(self, url):
        return self.c.get(f"/api/v1{url}", headers=self.h)

    def post(self, url, json=None):
        return self.c.post(f"/api/v1{url}", json=json, headers=self.h)

    def patch(self, url, json=None):
        return self.c.patch(f"/api/v1{url}", json=json, headers=self.h)

    def ok(self, method, url, json=None, code=None):
        r = self.get(url) if method == "get" else getattr(self, method)(url, json)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


@pytest.fixture()
def base(api):
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    goods = api.ok("post", "/items", {"code": "A001", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"}, 201)
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um, Lda", "nif": "5417000000",
                                             "payment_terms_days": 30}, 201)
    ft_series = api.ok("post", "/series", {"doc_type": "FT", "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
    wh = {w["code"]: w["id"] for w in api.ok("get", "/inventory/warehouses")}
    supplier = api.ok("post", "/purchasing/suppliers", {"code": "F001", "legal_name": "Fornecedor Um, Lda"}, 201)
    return {"goods": goods, "customer": customer, "ft_series": ft_series, "principal": wh["PRINCIPAL"], "supplier": supplier}


def _issue_ft(api, base, qty="10", price="1000"):
    doc = api.ok("post", "/sales/documents", {"doc_type": "FT", "series_id": base["ft_series"],
                 "customer_id": base["customer"]["id"],
                 "lines": [{"item_id": base["goods"]["id"], "quantity": qty, "unit_price": price}]}, 201)
    return api.ok("post", f"/sales/documents/{doc['id']}/issue")


def _receivable(api, base):
    items = api.ok("get", f"/accounts/open-items?kind=receivable&party_id={base['customer']['id']}")["items"]
    return items[0] if items else None


# ---------------------------------------------------------------------------
# Contas a receber (clientes)
# ---------------------------------------------------------------------------
def test_sales_invoice_creates_receivable(api, base):
    _issue_ft(api, base)
    item = _receivable(api, base)
    assert item is not None
    assert D(item["original_amount"]) == D("11400.00") and D(item["balance"]) == D("11400.00")
    assert item["source_doc_type"] == "FT"
    # o evento já foi consumido na emissão: sync não processa nada de novo
    assert api.ok("post", "/accounts/sync")["processed"] == 0


def test_receipt_allocates_and_settles(api, base):
    _issue_ft(api, base)                       # receber 11400
    item = _receivable(api, base)
    rec = api.ok("post", "/accounts/receipts", {"party_id": base["customer"]["id"], "amount": "11400.00",
                 "allocations": [{"open_item_id": item["id"], "amount": "11400.00"}]}, 201)
    assert D(rec["allocated_amount"]) == D("11400.00") and D(rec["unapplied"]) == 0
    assert _receivable(api, base) is None          # já não há documentos em aberto
    assert api.ok("get", "/accounts/balances?kind=receivable") == []


def test_partial_receipt_and_advance_then_allocate(api, base):
    _issue_ft(api, base)
    item = _receivable(api, base)
    api.ok("post", "/accounts/receipts", {"party_id": base["customer"]["id"], "amount": "5000.00",
           "allocations": [{"open_item_id": item["id"], "amount": "5000.00"}]}, 201)
    item = _receivable(api, base)
    assert D(item["balance"]) == D("6400.00") and item["status"] == "partially_settled"

    # recebimento adiantado (sem alocação): fica tudo por aplicar
    adv = api.ok("post", "/accounts/receipts", {"party_id": base["customer"]["id"], "amount": "10000.00"}, 201)
    assert D(adv["unapplied"]) == D("10000.00")
    # aplicar 6400 ao documento; sobram 3600 por aplicar
    adv = api.ok("post", f"/accounts/settlements/{adv['id']}/allocate",
                 {"allocations": [{"open_item_id": item["id"], "amount": "6400.00"}]})
    assert D(adv["unapplied"]) == D("3600.00")
    assert _receivable(api, base) is None


def test_over_allocation_blocked(api, base):
    _issue_ft(api, base)
    item = _receivable(api, base)
    r = api.post("/accounts/receipts", {"party_id": base["customer"]["id"], "amount": "20000.00",
                 "allocations": [{"open_item_id": item["id"], "amount": "20000.00"}]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "accounts.over_allocation"


# ---------------------------------------------------------------------------
# Contas a pagar (fornecedores)
# ---------------------------------------------------------------------------
def test_purchase_invoice_creates_payable_and_payment(api, base):
    order = api.ok("post", "/purchasing/orders", {"supplier_id": base["supplier"]["id"], "warehouse_id": base["principal"],
                   "lines": [{"item_id": base["goods"]["id"], "quantity": "10", "unit_price": "600"}]}, 201)
    api.ok("post", f"/purchasing/orders/{order['id']}/issue")
    inv = api.ok("post", "/purchasing/invoices", {"supplier_id": base["supplier"]["id"],
                 "supplier_invoice_number": "FT-9001", "order_id": order["id"]}, 201)
    api.ok("post", f"/purchasing/invoices/{inv['id']}/validate")

    payables = api.ok("get", f"/accounts/open-items?kind=payable&party_id={base['supplier']['id']}")["items"]
    assert len(payables) == 1 and D(payables[0]["balance"]) == D("6840.00")

    pay = api.ok("post", "/accounts/payments", {"party_id": base["supplier"]["id"], "amount": "6840.00",
                 "allocations": [{"open_item_id": payables[0]["id"], "amount": "6840.00"}]}, 201)
    assert D(pay["unapplied"]) == 0
    assert api.ok("get", "/accounts/balances?kind=payable") == []
