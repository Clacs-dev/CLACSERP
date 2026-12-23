"""SAF-T (AO): assinatura fiscal dos documentos e exportação do ficheiro de facturação."""

from decimal import Decimal
from xml.etree import ElementTree as ET

import pytest

from app.core.clock import today
from app.models import (
    Account,
    Company,
    Journal,
    JournalEntry,
    JournalEntryLine,
    OpenItem,
    PurchaseInvoice,
    SalesDocument,
    Settlement,
    SettlementAllocation,
    Supplier,
)
from app.models.base import utcnow
from app.services import saft
from tests.conftest import PASSWORD, login

YEAR = today().year
MONTH = today().month
NS = saft.NS
D = Decimal


class Api:
    def __init__(self, client, headers):
        self.c, self.h = client, headers

    def get(self, url, **kw):
        return self.c.get(f"/api/v1{url}", headers=self.h, **kw)

    def post(self, url, json=None, **kw):
        return self.c.post(f"/api/v1{url}", json=json, headers=self.h, **kw)

    def ok(self, method, url, json=None, code=None):
        r = getattr(self, method)(url, json) if method == "post" else getattr(self, method)(url)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


def q(el, *tags):
    return el.find("/".join(f"{{{NS}}}{t}" for t in tags))


def qall(el, *tags):
    return el.findall("/".join(f"{{{NS}}}{t}" for t in tags))


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


@pytest.fixture(autouse=True)
def signing_key():
    """Assina com uma chave RSA de teste, a menos que o próprio teste a limpe."""
    key = saft.generate_test_key()
    saft.set_signing_key(key)
    yield key
    saft.set_signing_key(None)


@pytest.fixture()
def setup(api, session_factory, org_a):
    with session_factory() as db:
        company = db.get(Company, org_a["company_id"])
        company.nif, company.address, company.city = "5000000000", "Av. Central 10", "Luanda"
        db.commit()
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    goods = api.ok("post", "/items", {"code": "A001", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"})
    service = api.ok("post", "/items", {"code": "S001", "description": "Montagem", "item_type": "service",
                                        "unit_id": units["H"], "tax_code_id": taxes["ISE"], "sale_price": "500"})
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um, Lda", "nif": "5417000000",
                                             "address": "Rua 1", "city": "Luanda", "payment_terms_days": 30})
    series = {t: api.ok("post", "/series", {"doc_type": t, "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
              for t in ("FT", "NC", "GR", "PP")}
    return {"taxes": taxes, "units": units, "goods": goods, "service": service, "customer": customer, "series": series}


def receive_stock(api, setup, quantity="100", unit_cost="600"):
    wh = next(w for w in api.ok("get", "/inventory/warehouses") if w["is_default"])
    mov = api.ok("post", "/inventory/movements", {"movement_type": "in", "warehouse_id": wh["id"],
                 "lines": [{"item_id": setup["goods"]["id"], "quantity": quantity, "unit_cost": unit_cost}]}, 201)
    api.ok("post", f"/inventory/movements/{mov['id']}/confirm")


def issue_doc(api, setup, doc_type, lines=None):
    body = {"doc_type": doc_type, "series_id": setup["series"][doc_type], "customer_id": setup["customer"]["id"],
            "lines": lines or [{"item_id": setup["goods"]["id"], "quantity": "5"}]}
    doc = api.ok("post", "/sales/documents", body, 201)
    return api.ok("post", f"/sales/documents/{doc['id']}/issue")


def issue_ft(api, setup, lines=None):
    body = {"doc_type": "FT", "series_id": setup["series"]["FT"], "customer_id": setup["customer"]["id"],
            "lines": lines or [{"item_id": setup["goods"]["id"], "quantity": "5"},
                               {"item_id": setup["service"]["id"], "quantity": "1"}]}
    doc = api.ok("post", "/sales/documents", body, 201)
    return api.ok("post", f"/sales/documents/{doc['id']}/issue")


def test_export_structure_and_signature(api, setup, session_factory, signing_key):
    issued = issue_ft(api, setup)
    assert issued["doc_number"] == f"FT A{YEAR}/1"
    # A assinatura vai no JSON do documento (para o frontend mostrar "assinado").
    assert issued["hash"] and issued["hash"] != "0"
    assert issued["hash_control"] is not None

    r = api.get(f"/sales/saft?year={YEAR}&month={MONTH}&accounting=false")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/xml")

    root = ET.fromstring(r.text)
    assert root.tag == f"{{{NS}}}AuditFile"
    assert q(root, "Header", "AuditFileVersion").text == "1.01_01"
    assert q(root, "Header", "TaxRegistrationNumber").text == "5000000000"
    assert q(root, "Header", "TaxAccountingBasis").text == "F"
    assert q(root, "Header", "CurrencyCode").text == "AOA"

    # MasterFiles
    customers = qall(root, "MasterFiles", "Customer")
    assert any(q(c, "CustomerID").text == "C001" for c in customers)
    products = {q(p, "ProductCode").text for p in qall(root, "MasterFiles", "Product")}
    assert {"A001", "S001"} <= products
    tax_codes = {q(e, "TaxCode").text for e in qall(root, "MasterFiles", "TaxTable", "TaxTableEntry")}
    assert {"NOR", "ISE"} <= tax_codes

    # SalesInvoices
    sales = q(root, "SourceDocuments", "SalesInvoices")
    assert q(sales, "NumberOfEntries").text == "1"
    inv = q(sales, "Invoice")
    assert q(inv, "InvoiceNo").text == f"FT A{YEAR}/1"
    assert q(inv, "InvoiceType").text == "FT"
    assert q(inv, "Hash").text and q(inv, "Hash").text != "0"
    assert q(inv, "DocumentStatus", "InvoiceStatus").text == "N"
    # Totais na moeda base, com 2 casas decimais.
    assert q(inv, "DocumentTotals", "NetTotal").text == "5500.00"
    assert q(inv, "DocumentTotals", "TaxPayable").text == "700.00"
    assert q(inv, "DocumentTotals", "GrossTotal").text == "6200.00"
    # A linha de IVA usa CreditAmount (factura); a isenta traz motivo e código.
    lines = qall(inv, "Line")
    assert q(lines[0], "CreditAmount").text == "5000.00"
    isenta = next(ln for ln in lines if q(ln, "Tax", "TaxCode").text == "ISE")
    assert q(isenta, "TaxExemptionCode").text == "M00"

    # A assinatura do documento verifica contra a chave pública (cadeia começa em "").
    with session_factory() as db:
        doc = db.query(SalesDocument).filter_by(doc_number=f"FT A{YEAR}/1").one()
        assert saft.verify_signature(doc, "", signing_key.public_key())


def test_hash_chain_links_previous_document(api, setup, session_factory, signing_key):
    issue_ft(api, setup)
    issue_ft(api, setup)
    with session_factory() as db:
        docs = db.query(SalesDocument).filter_by(doc_type="FT").order_by(SalesDocument.number).all()
        assert len(docs) == 2
        pub = signing_key.public_key()
        # 1º documento: hash anterior vazio. 2º: hash anterior = hash do 1º.
        assert saft.verify_signature(docs[0], "", pub)
        assert saft.verify_signature(docs[1], docs[0].hash, pub)
        # Verificar com a cadeia trocada falha (integridade).
        assert not saft.verify_signature(docs[1], "", pub)


def test_movement_and_working_documents_and_supplier(api, setup, org_a, session_factory, signing_key):
    receive_stock(api, setup)
    gr = issue_doc(api, setup, "GR", lines=[{"item_id": setup["goods"]["id"], "quantity": "3"}])
    pp = issue_doc(api, setup, "PP", lines=[{"item_id": setup["goods"]["id"], "quantity": "2"}])
    assert gr["doc_number"] == f"GR A{YEAR}/1" and pp["doc_number"] == f"PP A{YEAR}/1"

    # Fornecedor (aparece nas MasterFiles mesmo sem factura de compra).
    with session_factory() as db:
        company = db.get(Company, org_a["company_id"])
        db.add(Supplier(tenant_id=company.tenant_id, company_id=company.id, code="F001",
                        legal_name="Fornecedor Alfa, Lda", nif="5999000000", address="Rua F", city="Luanda"))
        db.commit()

    root = ET.fromstring(api.get(f"/sales/saft?year={YEAR}").text)

    # MovementOfGoods (guia)
    mg = q(root, "SourceDocuments", "MovementOfGoods")
    assert q(mg, "NumberOfMovementLines").text == "1"
    sm = q(mg, "StockMovement")
    assert q(sm, "DocumentNumber").text == f"GR A{YEAR}/1"
    assert q(sm, "MovementType").text == "GR"
    assert q(sm, "Hash").text and q(sm, "Hash").text != "0"
    assert q(sm, "DocumentStatus", "MovementStatus").text == "N"
    assert q(sm, "MovementStartTime") is not None

    # WorkingDocuments (proforma)
    wk = q(root, "SourceDocuments", "WorkingDocuments")
    wd = q(wk, "WorkDocument")
    assert q(wd, "DocumentNumber").text == f"PP A{YEAR}/1"
    assert q(wd, "WorkType").text == "PF"
    assert q(wd, "Hash").text and q(wd, "Hash").text != "0"

    # Supplier nas MasterFiles
    assert any(q(s, "SupplierID").text == "F001" for s in qall(root, "MasterFiles", "Supplier"))


def test_purchase_invoices_block(api, setup, org_a, session_factory):
    with session_factory() as db:
        company = db.get(Company, org_a["company_id"])
        db.add(Supplier(tenant_id=company.tenant_id, company_id=company.id, code="F001",
                        legal_name="Fornecedor Alfa, Lda", nif="5999000000"))
        db.flush()
        sup = db.query(Supplier).filter_by(company_id=company.id, code="F001").one()
        db.add(PurchaseInvoice(
            tenant_id=company.tenant_id, company_id=company.id, supplier_id=sup.id,
            supplier_invoice_number="FORN/2026/55", invoice_date=today(), status="validated",
            validated_at=utcnow(), currency="AOA", tax_base=D("80000"), tax_total=D("11200"), total=D("91200")))
        db.commit()

    root = ET.fromstring(api.get(f"/sales/saft?year={YEAR}").text)
    pi = q(root, "SourceDocuments", "PurchaseInvoices")
    assert q(pi, "NumberOfEntries").text == "1"
    inv = q(pi, "Invoice")
    assert q(inv, "SupplierID").text == "F001"
    assert q(inv, "PurchaseType").text == "FT"
    assert q(inv, "References", "Reference").text == "FORN/2026/55"
    assert q(inv, "DocumentTotals", "GrossTotal").text == "91200.00"


def test_integrated_payments_and_accounting(api, setup, org_a, session_factory):
    issued = issue_doc(api, setup, "FT", lines=[{"item_id": setup["goods"]["id"], "quantity": "1"}])
    cust_id = setup["customer"]["id"]
    with session_factory() as db:
        company = db.get(Company, org_a["company_id"])
        # A emissão da FT já criou o documento em aberto; reutiliza-se.
        oi = db.query(OpenItem).filter_by(company_id=company.id, source_doc_id=issued["id"]).one()
        s = Settlement(tenant_id=company.tenant_id, company_id=company.id, kind="receipt",
                       party_type="customer", party_id=cust_id, party_name="Cliente Um, Lda",
                       settlement_date=today(), method="transfer", currency="AOA", amount=D("1140"),
                       status="confirmed", number=1, doc_number=f"RC A{YEAR}/1", submitted_by="u1")
        db.add(s)
        db.flush()
        db.add(SettlementAllocation(settlement_id=s.id, open_item_id=oi.id, amount=D("1140")))
        journal = db.query(Journal).filter_by(company_id=company.id).first()
        accs = db.query(Account).filter_by(company_id=company.id, is_postable=True).limit(2).all()
        je = JournalEntry(tenant_id=company.tenant_id, company_id=company.id, journal_id=journal.id,
                          entry_date=today(), description="Venda a cliente", status="posted", number=1,
                          doc_number=f"{journal.code} A{YEAR}/1", total_debit=D("1140"), total_credit=D("1140"),
                          posted_at=utcnow())
        db.add(je)
        db.flush()
        db.add(JournalEntryLine(entry_id=je.id, account_id=accs[0].id, account_code=accs[0].code,
                                debit=D("1140"), credit=D("0"), description="Dívida do cliente"))
        db.add(JournalEntryLine(entry_id=je.id, account_id=accs[1].id, account_code=accs[1].code,
                                debit=D("0"), credit=D("1140"), description="Venda"))
        db.commit()

    root = ET.fromstring(api.get(f"/sales/saft?year={YEAR}").text)
    assert q(root, "Header", "TaxAccountingBasis").text == "I"

    # GeneralLedgerAccounts nas MasterFiles (todo o plano de contas)
    gl_codes = {q(a, "AccountID").text for a in qall(root, "MasterFiles", "GeneralLedgerAccounts", "Account")}
    assert len(gl_codes) >= 2

    # GeneralLedgerEntries
    gle = q(root, "GeneralLedgerEntries")
    assert q(gle, "NumberOfEntries").text == "1"
    tx = q(gle, "Journal", "Transaction")
    assert q(tx, "Lines", "DebitLine", "DebitAmount").text == "1140.00"
    assert q(tx, "Lines", "CreditLine", "CreditAmount").text == "1140.00"

    # Payments (recibo)
    pm = q(root, "SourceDocuments", "Payments")
    assert q(pm, "NumberOfEntries").text == "1"
    pay = q(pm, "Payment")
    assert q(pay, "PaymentRefNo").text == f"RC A{YEAR}/1"
    assert q(pay, "PaymentType").text == "RC"
    assert q(pay, "CustomerID").text == "C001"
    assert q(pay, "Line", "SourceDocumentID", "OriginatingON").text == issued["doc_number"]
    assert q(pay, "Line", "CreditAmount").text == "1140.00"


def test_unsigned_without_key_is_still_well_formed(api, setup):
    saft.set_signing_key(None)
    issue_ft(api, setup)
    r = api.get(f"/sales/saft?year={YEAR}")
    assert r.status_code == 200
    inv = q(ET.fromstring(r.text), "SourceDocuments", "SalesInvoices", "Invoice")
    assert q(inv, "Hash").text == "0"
    assert q(inv, "HashControl").text == "0"


def test_withholding_tax_by_type(api, setup):
    units, taxes = setup["units"], setup["taxes"]
    rent = api.ok("post", "/items", {"code": "R001", "description": "Renda", "item_type": "service", "unit_id": units["H"],
                  "tax_code_id": taxes["ISE"], "sale_price": "2000", "retention_rate": "15", "retention_tax_type": "IPU"})
    fee = api.ok("post", "/items", {"code": "H001", "description": "Consultoria", "item_type": "service",
                 "unit_id": units["H"], "tax_code_id": taxes["ISE"], "sale_price": "1000", "retention_rate": "6.5"})
    assert (rent["retention_tax_type"], fee["retention_tax_type"]) == ("IPU", None)
    ft = issue_ft(api, setup, [{"item_id": i["id"], "quantity": "1"} for i in (rent, fee, setup["service"])])
    nc = api.ok("post", f"/sales/documents/{ft['id']}/convert", {"target_type": "NC", "reason": "Anulação da renda",
                "lines": [{"source_line_id": ft["lines"][0]["id"], "quantity": "1"}]}, 201)
    api.ok("post", f"/sales/documents/{nc['id']}/issue")
    issue_ft(api, setup)  # sem retenção: não leva o bloco

    root = ET.fromstring(api.get(f"/sales/saft?year={YEAR}").text)
    found = {q(inv, "InvoiceNo").text: [(q(w, "WithholdingTaxType").text, q(w, "WithholdingTaxAmount").text)
                                        for w in qall(inv, "WithholdingTax")]
             for inv in qall(root, "SourceDocuments", "SalesInvoices", "Invoice")}
    assert found[ft["doc_number"]] == [("IPU", "300.00"), ("II", "65.00")]
    assert found[f"NC A{YEAR}/1"] == [("IPU", "300.00")]
    assert found[f"FT A{YEAR}/2"] == []
    invoice = qall(root, "SourceDocuments", "SalesInvoices", "Invoice")[0]
    assert [c.tag.split("}")[1] for c in invoice][-3:] == ["DocumentTotals", "WithholdingTax", "WithholdingTax"]
    assert api.post("/items", {"code": "X", "description": "X", "unit_id": units["H"], "tax_code_id": taxes["ISE"],
                               "retention_tax_type": "XPTO"}).status_code == 422
