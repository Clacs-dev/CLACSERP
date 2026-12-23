"""SAF-T (AO) — assinatura fiscal dos documentos e exportação do ficheiro de facturação.

Base legal: Decreto Presidencial 312/2018 (AGT). Esquema: urn:OECD:StandardAuditFile-Tax:AO_1.01_01
(ficheiro SAFTAO1.01_01.xsd). Âmbito desta versão: Header + MasterFiles (Customer, Product,
TaxTable) + SourceDocuments/SalesInvoices (FT, FR, NC, ND).

Assinatura: cada documento fiscal leva um `Hash` (RSA sobre uma cadeia encadeada por série),
fixado no momento da emissão para que o ficheiro seja reproduzível e verificável. Modelo tipo-PT,
adaptado à AGT (RSA-SHA256). A chave privada vem da configuração; sem chave o `Hash` é "0" e o
ficheiro não é válido para a AGT (ver mini-manual em docs/SAF-T_AO.md).
"""

from __future__ import annotations

import base64
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from xml.etree import ElementTree as ET

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.clock import today
from app.models import (
    Account,
    Company,
    Customer,
    Item,
    Journal,
    JournalEntry,
    OpenItem,
    PurchaseInvoice,
    SalesDocument,
    Settlement,
    Supplier,
    TaxCode,
)

NS = "urn:OECD:StandardAuditFile-Tax:AO_1.01_01"
VERSION = "1.01_01"
CENT = Decimal("0.01")
ZERO = Decimal(0)

# Blocos de SourceDocuments por tipo de documento de venda.
INVOICE_TYPES = ("FT", "FR", "NC", "ND")  # SalesInvoices
MOVEMENT_TYPES = ("GR",)                  # MovementOfGoods (guias)
WORK_TYPES = ("PP",)                      # WorkingDocuments (proformas)
# Todos os documentos fiscais/relevantes levam cadeia de Hash, fixada na emissão.
SIGNED_TYPES = INVOICE_TYPES + MOVEMENT_TYPES + WORK_TYPES
# Em SAF-T as facturas/notas de débito registam-se como crédito; as notas de crédito como débito.
DEBIT_TYPES = ("NC",)
# WorkType (WorkingDocuments) por tipo interno.
WORK_TYPE_CODE = {"PP": "PF"}  # proposta/proforma -> PF
# Meio de pagamento (Settlement.method) -> PaymentMechanism do SAF-T.
PAYMENT_MECHANISM = {"transfer": "TB", "cash": "NU", "cheque": "CH", "card": "CD", "mb": "MB"}

# Chave injectada em testes (tem prioridade sobre a configuração). Ver set_signing_key.
_override_key: RSAPrivateKey | None = None


# ---------------------------------------------------------------------------
# Chave de assinatura
# ---------------------------------------------------------------------------
def set_signing_key(key: RSAPrivateKey | None) -> None:
    """Define (ou limpa) a chave usada para assinar. Usado nos testes."""
    global _override_key
    _override_key = key


def _signing_key() -> RSAPrivateKey | None:
    if _override_key is not None:
        return _override_key
    s = get_settings()
    pem: bytes | None = None
    if s.saft_private_key.strip():
        pem = s.saft_private_key.encode()
    elif s.saft_private_key_path.strip():
        try:
            with open(s.saft_private_key_path, "rb") as fh:
                pem = fh.read()
        except OSError:
            return None
    if not pem:
        return None
    key = serialization.load_pem_private_key(pem, password=None)
    return key if isinstance(key, RSAPrivateKey) else None


def generate_test_key() -> RSAPrivateKey:
    """Chave RSA 1024 bits (Hash <= 172 caracteres em base64). Para testes/desenvolvimento."""
    return rsa.generate_private_key(public_exponent=65537, key_size=1024)


# ---------------------------------------------------------------------------
# Montantes (sempre na moeda base da empresa, convertidos pelo câmbio do documento)
# ---------------------------------------------------------------------------
def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _base(doc: SalesDocument, value: Decimal) -> Decimal:
    return _money(value * doc.exchange_rate)


def _two(value: Decimal) -> str:
    return f"{value:.2f}"


def _num(value: Decimal) -> str:
    # Decimal em ponto fixo (sem notação exponencial), para quantidades/preços/taxas.
    return f"{Decimal(value):f}"


def gross_total_base(doc: SalesDocument) -> Decimal:
    return _base(doc, doc.total)


# ---------------------------------------------------------------------------
# Assinatura (cadeia de Hash por série)
# ---------------------------------------------------------------------------
def _dt(value) -> str:
    """Data/hora em UTC. O PostgreSQL devolve `timestamptz` no fuso da sessão; o SQLite devolve sem fuso
    (gravado em UTC). Normalizar evita que a assinatura e o SAF-T dependam do fuso do servidor."""
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S")


def _signature_payload(doc: SalesDocument, previous_hash: str) -> str:
    """Cadeia assinada: Data;DataHoraRegisto;NºDocumento;TotalComImposto;HashAnterior."""
    system_entry = _dt(doc.issued_at)
    return f"{doc.issue_date:%Y-%m-%d};{system_entry};{doc.doc_number};{_two(gross_total_base(doc))};{previous_hash}"


def _previous_hash(db: Session, doc: SalesDocument) -> str:
    prev = db.scalar(
        select(SalesDocument.hash)
        .where(
            SalesDocument.series_id == doc.series_id,
            SalesDocument.number.is_not(None),
            SalesDocument.number < doc.number,
            SalesDocument.hash.is_not(None),
            SalesDocument.hash != "0",
        )
        .order_by(SalesDocument.number.desc())
        .limit(1)
    )
    return prev or ""


def stamp_signature(db: Session, doc: SalesDocument) -> None:
    """Fixa `hash`/`hash_control` do documento na emissão. Sem chave configurada, Hash="0"."""
    if doc.doc_type not in SIGNED_TYPES:
        return
    key = _signing_key()
    if key is None:
        doc.hash = "0"
        doc.hash_control = "0"
        return
    payload = _signature_payload(doc, _previous_hash(db, doc))
    signature = key.sign(payload.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    doc.hash = base64.b64encode(signature).decode("ascii")
    doc.hash_control = get_settings().saft_key_version or "0"


def verify_signature(doc: SalesDocument, previous_hash: str, public_key) -> bool:
    """Verifica a assinatura de um documento dada a hash anterior da cadeia. Para testes/auditoria."""
    if not doc.hash or doc.hash == "0":
        return False
    try:
        public_key.verify(
            base64.b64decode(doc.hash),
            _signature_payload(doc, previous_hash).encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Mapeamento de impostos para a tabela SAF-T (AO)
# ---------------------------------------------------------------------------
def _agt_tax_code(rate: Decimal, exemption_code: str | None) -> str:
    if exemption_code or rate == 0:
        return "ISE"
    if rate >= 14:
        return "NOR"
    if rate > 0:
        return "RED"
    return "OUT"


# ---------------------------------------------------------------------------
# Construção do XML
# ---------------------------------------------------------------------------
def _el(parent: ET.Element, tag: str, text: str | None = None) -> ET.Element:
    child = ET.SubElement(parent, f"{{{NS}}}{tag}")
    if text is not None:
        child.text = text
    return child


def _address(parent: ET.Element, tag: str, detail: str | None, city: str | None,
             country: str, fixed_country: bool = False) -> None:
    node = _el(parent, tag)
    _el(node, "AddressDetail", detail or "Desconhecido")
    _el(node, "City", city or "Desconhecido")
    _el(node, "Country", "AO" if fixed_country else (country or "AO"))


def _header(root: ET.Element, company: Company, year: int, start: date, end: date, accounting: bool) -> None:
    s = get_settings()
    h = _el(root, "Header")
    _el(h, "AuditFileVersion", VERSION)
    _el(h, "CompanyID", company.code)
    _el(h, "TaxRegistrationNumber", company.nif or "999999999")
    _el(h, "TaxAccountingBasis", "I" if accounting else "F")  # I = Integrado (com contabilidade), F = Facturação
    _el(h, "CompanyName", company.legal_name)
    ca = _el(h, "CompanyAddress")
    _el(ca, "AddressDetail", company.address or "Desconhecido")
    _el(ca, "City", company.city or "Desconhecido")
    _el(ca, "Country", "AO")
    _el(h, "FiscalYear", str(year))
    _el(h, "StartDate", start.isoformat())
    _el(h, "EndDate", end.isoformat())
    _el(h, "CurrencyCode", "AOA" if company.base_currency not in ("AOA", "USD") else company.base_currency)
    _el(h, "DateCreated", today().isoformat())
    _el(h, "TaxEntity", s.saft_tax_entity)
    _el(h, "ProductCompanyTaxID", s.saft_product_company_tax_id)
    _el(h, "SoftwareValidationNumber", s.saft_software_validation_number or "0")
    _el(h, "ProductID", s.saft_product_id)
    _el(h, "ProductVersion", s.saft_product_version)


def _master_files(root: ET.Element, customers: list[Customer], suppliers, items: list[Item],
                  tax_entries: list[tuple[str, str, Decimal]], gl=None) -> None:
    mf = _el(root, "MasterFiles")
    if gl is not None:
        _gl_accounts(mf, *gl)
    for c in customers:
        node = _el(mf, "Customer")
        _el(node, "CustomerID", c.code)
        _el(node, "AccountID", "Desconhecido")
        _el(node, "CustomerTaxID", c.nif or "999999999")
        _el(node, "CompanyName", c.name)
        _address(node, "BillingAddress", c.address, c.city, c.country)
        _el(node, "SelfBillingIndicator", "0")
    _supplier(mf, suppliers)
    for it in items:
        node = _el(mf, "Product")
        _el(node, "ProductType", "S" if it.is_service else "P")
        _el(node, "ProductCode", it.code)
        _el(node, "ProductDescription", it.description)
        _el(node, "ProductNumberCode", it.barcode or it.code)
    if tax_entries:
        tt = _el(mf, "TaxTable")
        for tax_code, description, rate in tax_entries:
            entry = _el(tt, "TaxTableEntry")
            _el(entry, "TaxType", "IVA")
            _el(entry, "TaxCountryRegion", "AO")
            _el(entry, "TaxCode", tax_code)
            _el(entry, "Description", description)
            _el(entry, "TaxPercentage", _num(rate))


def _doc_status(parent: ET.Element, status_tag: str, date_tag: str, issued_at, source_id: str) -> None:
    st = _el(parent, "DocumentStatus")
    _el(st, status_tag, "N")
    _el(st, date_tag, _dt(issued_at))
    _el(st, "SourceID", source_id)
    _el(st, "SourceBilling", "P")


def _line(inv: ET.Element, doc: SalesDocument, line, debit: bool, tax_point: bool = True) -> None:
    node = _el(inv, "Line")
    _el(node, "LineNumber", str(line.line_no))
    _el(node, "ProductCode", line.item_code)
    _el(node, "ProductDescription", line.description)
    _el(node, "Quantity", _num(line.quantity))
    _el(node, "UnitOfMeasure", line.unit_code)
    _el(node, "UnitPrice", _two(_base(doc, line.unit_price)))
    if tax_point:
        _el(node, "TaxPointDate", doc.issue_date.isoformat())
    _el(node, "Description", line.description)
    _el(node, "DebitAmount" if debit else "CreditAmount", _two(_base(doc, line.base_amount)))
    tax = _el(node, "Tax")
    _el(tax, "TaxType", "IVA")
    _el(tax, "TaxCountryRegion", "AO")
    _el(tax, "TaxCode", _agt_tax_code(line.tax_rate, line.exemption_code))
    _el(tax, "TaxPercentage", _num(line.tax_rate))
    if line.tax_rate == 0 or line.exemption_code:
        reason = (line.exemption_reason or "Isento nos termos da legislacao em vigor")[:60]
        if len(reason) < 6:
            reason = "Isento nos termos da legislacao em vigor"
        _el(node, "TaxExemptionReason", reason)
        _el(node, "TaxExemptionCode", line.exemption_code or "M99")


def _src(doc: SalesDocument) -> str:
    return (doc.issued_by or "0")[:30]


def _entry(doc: SalesDocument) -> str:
    return _dt(doc.issued_at)


def _totals(parent: ET.Element, doc: SalesDocument) -> None:
    totals = _el(parent, "DocumentTotals")
    _el(totals, "TaxPayable", _two(_base(doc, doc.tax_total)))
    _el(totals, "NetTotal", _two(_base(doc, doc.tax_base)))
    _el(totals, "GrossTotal", _two(gross_total_base(doc)))
    if doc.currency and doc.currency != "AOA":
        cur = _el(totals, "Currency")
        _el(cur, "CurrencyCode", doc.currency)
        _el(cur, "CurrencyAmount", _two(_money(doc.total)))
        _el(cur, "ExchangeRate", _num(doc.exchange_rate))


def _withholding(parent: ET.Element, doc: SalesDocument) -> None:
    """Retenção na fonte feita pelo cliente, uma entrada por tipo de imposto retido."""
    groups: dict[str, list] = defaultdict(list)
    for line in doc.lines:
        if line.retention_amount:
            groups[line.retention_tax_type or "II"].append(line)
    for tax_type, lines in groups.items():
        rates = sorted({line.retention_rate for line in lines})
        node = _el(parent, "WithholdingTax")
        _el(node, "WithholdingTaxType", tax_type)
        _el(node, "WithholdingTaxDescription", ("Retencao na fonte " + ", ".join(f"{_num(r)}%" for r in rates))[:60])
        _el(node, "WithholdingTaxAmount", _two(_base(doc, sum((line.retention_amount for line in lines), ZERO))))


def _invoice(parent: ET.Element, doc: SalesDocument, customer_code: str) -> None:
    debit = doc.doc_type in DEBIT_TYPES
    inv = _el(parent, "Invoice")
    _el(inv, "InvoiceNo", doc.doc_number)
    _doc_status(inv, "InvoiceStatus", "InvoiceStatusDate", doc.issued_at, _src(doc))
    _el(inv, "Hash", doc.hash or "0")
    _el(inv, "HashControl", doc.hash_control or "0")
    _el(inv, "Period", str(doc.issue_date.month))
    _el(inv, "InvoiceDate", doc.issue_date.isoformat())
    _el(inv, "InvoiceType", doc.doc_type)
    sr = _el(inv, "SpecialRegimes")
    _el(sr, "SelfBillingIndicator", "0")
    _el(sr, "CashVATSchemeIndicator", "0")
    _el(sr, "ThirdPartiesBillingIndicator", "0")
    _el(inv, "SourceID", _src(doc))
    _el(inv, "SystemEntryDate", _entry(doc))
    _el(inv, "CustomerID", customer_code)
    for line in doc.lines:
        _line(inv, doc, line, debit)
    _totals(inv, doc)
    _withholding(inv, doc)


def _stock_movement(parent: ET.Element, doc: SalesDocument, customer_code: str) -> None:
    mv = _el(parent, "StockMovement")
    _el(mv, "DocumentNumber", doc.doc_number)
    _doc_status(mv, "MovementStatus", "MovementStatusDate", doc.issued_at, _src(doc))
    _el(mv, "Hash", doc.hash or "0")
    _el(mv, "HashControl", doc.hash_control or "0")
    _el(mv, "Period", str(doc.issue_date.month))
    _el(mv, "MovementDate", doc.issue_date.isoformat())
    _el(mv, "MovementType", "GR")
    _el(mv, "SystemEntryDate", _entry(doc))
    _el(mv, "CustomerID", customer_code)
    _el(mv, "SourceID", _src(doc))
    _el(mv, "MovementStartTime", _entry(doc))
    for line in doc.lines:
        _line(mv, doc, line, doc.doc_type in DEBIT_TYPES, tax_point=False)
    _totals(mv, doc)


def _work_document(parent: ET.Element, doc: SalesDocument, customer_code: str) -> None:
    wd = _el(parent, "WorkDocument")
    _el(wd, "DocumentNumber", doc.doc_number)
    _doc_status(wd, "WorkStatus", "WorkStatusDate", doc.issued_at, _src(doc))
    _el(wd, "Hash", doc.hash or "0")
    _el(wd, "HashControl", doc.hash_control or "0")
    _el(wd, "Period", str(doc.issue_date.month))
    _el(wd, "WorkDate", doc.issue_date.isoformat())
    _el(wd, "WorkType", WORK_TYPE_CODE.get(doc.doc_type, "OU"))
    _el(wd, "SourceID", _src(doc))
    _el(wd, "SystemEntryDate", _entry(doc))
    _el(wd, "CustomerID", customer_code)
    for line in doc.lines:
        _line(wd, doc, line, doc.doc_type in DEBIT_TYPES)
    _totals(wd, doc)


def _supplier(mf: ET.Element, suppliers) -> None:
    for s in suppliers:
        node = _el(mf, "Supplier")
        _el(node, "SupplierID", s.code)
        _el(node, "AccountID", "Desconhecido")
        _el(node, "SupplierTaxID", s.nif or "999999999")
        _el(node, "CompanyName", s.legal_name)
        addr = _el(node, "BillingAddress")
        _el(addr, "AddressDetail", s.address or "Desconhecido")
        _el(addr, "City", s.city or "Desconhecido")
        _el(addr, "Country", s.country or "AO")
        _el(node, "SelfBillingIndicator", "0")


def _purchase_invoice(parent: ET.Element, inv_doc, supplier_code: str, rate) -> None:
    inv = _el(parent, "Invoice")
    _el(inv, "InvoiceNo", inv_doc.doc_number or inv_doc.supplier_invoice_number)
    ref = _el(inv, "References")
    _el(ref, "Reference", inv_doc.supplier_invoice_number)
    _el(ref, "InvoiceDate", inv_doc.invoice_date.isoformat())
    _el(inv, "Hash", "0")  # factura recebida do fornecedor: não é assinada por nós
    _el(inv, "SourceID", (inv_doc.validated_by or "0")[:30])
    _el(inv, "Period", str(inv_doc.invoice_date.month))
    _el(inv, "InvoiceDate", inv_doc.invoice_date.isoformat())
    _el(inv, "PurchaseType", "FT")
    _el(inv, "SupplierID", supplier_code)
    totals = _el(inv, "DocumentTotals")
    _el(totals, "TaxPayable", _two(_money(inv_doc.tax_total * rate)))
    _el(totals, "NetTotal", _two(_money(inv_doc.tax_base * rate)))
    _el(totals, "GrossTotal", _two(_money(inv_doc.total * rate)))
    if inv_doc.currency and inv_doc.currency != "AOA":
        cur = _el(totals, "Currency")
        _el(cur, "CurrencyCode", inv_doc.currency)
        _el(cur, "CurrencyAmount", _two(_money(inv_doc.total)))
        _el(cur, "ExchangeRate", _num(rate))


# ---------------------------------------------------------------------------
# Payments (recibos de clientes)
# ---------------------------------------------------------------------------
def _payment(parent: ET.Element, s: Settlement, customer_code: dict, open_items: dict) -> None:
    rate = s.exchange_rate or 1  # valores do SAF-T em moeda base
    pay = _el(parent, "Payment")
    _el(pay, "PaymentRefNo", s.doc_number or f"RC/{s.number or 0}")
    _el(pay, "Period", str(s.settlement_date.month))
    _el(pay, "TransactionDate", s.settlement_date.isoformat())
    _el(pay, "PaymentType", "RC")
    st = _el(pay, "DocumentStatus")
    if s.status == "reversed":
        _el(st, "PaymentStatus", "A")
        _el(st, "PaymentStatusDate", _dt(s.reversed_at))
        _el(st, "Reason", (s.reversal_reason or "Estorno")[:50])
        _el(st, "SourceID", (s.reversed_by or "0")[:30])
    else:
        _el(st, "PaymentStatus", "N")
        _el(st, "PaymentStatusDate", _dt(s.created_at))
        _el(st, "SourceID", (s.submitted_by or "0")[:30])
    _el(st, "SourcePayment", "P")
    pm = _el(pay, "PaymentMethod")
    _el(pm, "PaymentMechanism", PAYMENT_MECHANISM.get(s.method, "OU"))
    _el(pm, "PaymentAmount", _two(_money(s.amount * rate)))
    _el(pm, "PaymentDate", s.settlement_date.isoformat())
    _el(pay, "SourceID", (s.submitted_by or "0")[:30])
    _el(pay, "SystemEntryDate", _dt(s.created_at))
    _el(pay, "CustomerID", customer_code.get(s.party_id, "Desconhecido"))
    for i, al in enumerate(s.allocations, start=1):
        oi = open_items.get(al.open_item_id)
        ln = _el(pay, "Line")
        _el(ln, "LineNumber", str(i))
        sd = _el(ln, "SourceDocumentID")
        _el(sd, "OriginatingON", (oi.source_doc_number if oi else None) or "Desconhecido")
        _el(sd, "InvoiceDate", (oi.issue_date if oi else s.settlement_date).isoformat())
        _el(ln, "CreditAmount", _two(_money(al.amount * rate)))
    tot = _el(pay, "DocumentTotals")
    _el(tot, "TaxPayable", "0.00")
    _el(tot, "NetTotal", _two(_money(s.amount * rate)))
    _el(tot, "GrossTotal", _two(_money(s.amount * rate)))


# ---------------------------------------------------------------------------
# Contabilidade: GeneralLedgerAccounts + GeneralLedgerEntries
# ---------------------------------------------------------------------------
def _gl_balances(db: Session, company_id: str, start: date, end: date):
    accounts = db.scalars(
        select(Account).where(Account.company_id == company_id).order_by(Account.code)
    ).all()
    acc_by_id = {a.id: a for a in accounts}
    entries = db.scalars(
        select(JournalEntry).where(
            JournalEntry.company_id == company_id,
            JournalEntry.status == "posted",
            JournalEntry.entry_date <= end,
        )
    ).all()
    open_net: dict[str, Decimal] = defaultdict(lambda: ZERO)
    close_net: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for e in entries:
        for ln in e.lines:
            code = ln.account_code or (acc_by_id[ln.account_id].code if ln.account_id in acc_by_id else None)
            if code is None:
                continue
            delta = (ln.debit or ZERO) - (ln.credit or ZERO)
            close_net[code] += delta
            if e.entry_date < start:
                open_net[code] += delta
    return accounts, open_net, close_net


def _gl_accounts(mf: ET.Element, accounts, open_net: dict, close_net: dict) -> None:
    gl = _el(mf, "GeneralLedgerAccounts")
    for a in accounts:
        on, cn = open_net.get(a.code, ZERO), close_net.get(a.code, ZERO)
        node = _el(gl, "Account")
        _el(node, "AccountID", a.code)
        _el(node, "AccountDescription", a.name)
        _el(node, "OpeningDebitBalance", _two(on if on > 0 else ZERO))
        _el(node, "OpeningCreditBalance", _two(-on if on < 0 else ZERO))
        _el(node, "ClosingDebitBalance", _two(cn if cn > 0 else ZERO))
        _el(node, "ClosingCreditBalance", _two(-cn if cn < 0 else ZERO))
        _el(node, "GroupingCategory", "GM" if a.is_postable else "GR")


def _gl_line(parent: ET.Element, tag: str, amount_tag: str, ln, entry: JournalEntry, rid: int) -> None:
    node = _el(parent, tag)
    _el(node, "RecordID", str(rid))
    _el(node, "AccountID", ln.account_code or "")
    _el(node, "SystemEntryDate", _dt(entry.posted_at or entry.created_at))
    _el(node, "Description", (ln.description or entry.description or "-")[:200])
    _el(node, amount_tag, _two(ln.debit if tag == "DebitLine" else ln.credit))


def _transaction(jn: ET.Element, entry: JournalEntry, journal: Journal | None) -> None:
    jcode = journal.code if journal else "J"
    tx = _el(jn, "Transaction")
    _el(tx, "TransactionID", f"{entry.entry_date.isoformat()} {jcode} {entry.number or 0}")
    _el(tx, "Period", str(entry.entry_date.month))
    _el(tx, "TransactionDate", entry.entry_date.isoformat())
    _el(tx, "SourceID", (entry.posted_by or "0")[:30])
    _el(tx, "Description", (entry.description or "-")[:200])
    _el(tx, "DocArchivalNumber", (entry.doc_number or str(entry.number or 0))[:20])
    _el(tx, "TransactionType", "N")
    _el(tx, "GLPostingDate", (entry.posted_at.date() if entry.posted_at else entry.entry_date).isoformat())
    lines = _el(tx, "Lines")
    rid = 0
    for ln in entry.lines:
        if (ln.debit or ZERO) > 0:
            rid += 1
            _gl_line(lines, "DebitLine", "DebitAmount", ln, entry, rid)
    for ln in entry.lines:
        if (ln.credit or ZERO) > 0:
            rid += 1
            _gl_line(lines, "CreditLine", "CreditAmount", ln, entry, rid)


def _gl_entries(source: ET.Element, db: Session, company_id: str, start: date, end: date) -> None:
    entries = db.scalars(
        select(JournalEntry).where(
            JournalEntry.company_id == company_id,
            JournalEntry.status == "posted",
            JournalEntry.entry_date >= start,
            JournalEntry.entry_date <= end,
        ).order_by(JournalEntry.entry_date, JournalEntry.number)
    ).all()
    if not entries:
        return
    journals = {j.id: j for j in db.scalars(select(Journal).where(Journal.company_id == company_id)).all()}
    gl = _el(source, "GeneralLedgerEntries")
    _el(gl, "NumberOfEntries", str(len(entries)))
    _el(gl, "TotalDebit", _two(sum((e.total_debit for e in entries), ZERO)))
    _el(gl, "TotalCredit", _two(sum((e.total_credit for e in entries), ZERO)))
    by_journal: dict[str, list] = defaultdict(list)
    for e in entries:
        by_journal[e.journal_id].append(e)
    for jid, ents in by_journal.items():
        journal = journals.get(jid)
        jn = _el(gl, "Journal")
        _el(jn, "JournalID", (journal.code if journal else jid)[:30])
        _el(jn, "Description", (journal.name if journal else "-")[:200])
        for e in ents:
            _transaction(jn, e, journal)


# ---------------------------------------------------------------------------
# API pública: construir o ficheiro
# ---------------------------------------------------------------------------
def _period(company: Company, year: int, month: int | None) -> tuple[date, date]:
    if month:
        start = date(year, month, 1)
        first_next = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        return start, date.fromordinal(first_next.toordinal() - 1)
    return date(year, 1, 1), date(year, 12, 31)


def build_saft(db: Session, company: Company, year: int, month: int | None = None,
               accounting: bool = True) -> str:
    """Devolve o XML do SAF-T (AO) para o período. accounting=True inclui contabilidade (base I);
    accounting=False gera um ficheiro só de facturação (base F)."""
    start, end = _period(company, year, month)
    docs = db.scalars(
        select(SalesDocument)
        .where(
            SalesDocument.company_id == company.id,
            SalesDocument.doc_type.in_(SIGNED_TYPES),
            SalesDocument.number.is_not(None),
            SalesDocument.issue_date >= start,
            SalesDocument.issue_date <= end,
        )
        .order_by(SalesDocument.doc_type, SalesDocument.number)
    ).all()
    invoices = [d for d in docs if d.doc_type in INVOICE_TYPES]
    movements = [d for d in docs if d.doc_type in MOVEMENT_TYPES]
    workdocs = [d for d in docs if d.doc_type in WORK_TYPES]

    purchases = db.scalars(
        select(PurchaseInvoice)
        .where(
            PurchaseInvoice.company_id == company.id,
            PurchaseInvoice.validated_at.is_not(None),
            PurchaseInvoice.invoice_date >= start,
            PurchaseInvoice.invoice_date <= end,
        )
        .order_by(PurchaseInvoice.invoice_date, PurchaseInvoice.number)
    ).all()

    receipts = db.scalars(
        select(Settlement)
        .where(
            Settlement.company_id == company.id,
            Settlement.kind == "receipt",
            Settlement.status.in_(("confirmed", "reversed")),
            Settlement.settlement_date >= start,
            Settlement.settlement_date <= end,
        )
        .order_by(Settlement.settlement_date, Settlement.number)
    ).all()
    receipts = [s for s in receipts if s.allocations]
    open_items = {
        oi.id: oi for oi in db.scalars(select(OpenItem).where(OpenItem.company_id == company.id)).all()
    }

    customers = db.scalars(
        select(Customer).where(Customer.company_id == company.id).order_by(Customer.code)
    ).all()
    suppliers = db.scalars(
        select(Supplier).where(Supplier.company_id == company.id).order_by(Supplier.code)
    ).all()
    items = db.scalars(select(Item).where(Item.company_id == company.id).order_by(Item.code)).all()
    customer_code = {c.id: c.code for c in customers}
    supplier_code = {s.id: s.code for s in suppliers}

    # Tabela de impostos: entradas distintas (código AGT + taxa) usadas nas linhas do período.
    tax_entries: dict[str, tuple[str, str, Decimal]] = {}
    for doc in docs:
        for line in doc.lines:
            code = _agt_tax_code(line.tax_rate, line.exemption_code)
            key = f"{code}:{line.tax_rate}"
            if key not in tax_entries:
                desc = "Isento" if code == "ISE" else f"IVA {_num(line.tax_rate)}%"
                tax_entries[key] = (code, desc, line.tax_rate)

    gl_data = _gl_balances(db, company.id, start, end) if accounting else None

    ET.register_namespace("", NS)
    root = ET.Element(f"{{{NS}}}AuditFile")
    _header(root, company, year, start, end, accounting)
    _master_files(root, customers, suppliers, items, list(tax_entries.values()), gl=gl_data)
    if accounting:
        _gl_entries(root, db, company.id, start, end)
    source = _el(root, "SourceDocuments")

    # SalesInvoices
    sales = _el(source, "SalesInvoices")
    _el(sales, "NumberOfEntries", str(len(invoices)))
    _el(sales, "TotalDebit", _two(sum((_base(d, d.tax_base) for d in invoices if d.doc_type in DEBIT_TYPES), ZERO)))
    _el(sales, "TotalCredit", _two(sum((_base(d, d.tax_base) for d in invoices if d.doc_type not in DEBIT_TYPES), ZERO)))
    for doc in invoices:
        _invoice(sales, doc, customer_code.get(doc.customer_id, "Desconhecido"))

    # MovementOfGoods (guias de remessa)
    if movements:
        mg = _el(source, "MovementOfGoods")
        _el(mg, "NumberOfMovementLines", str(len(movements)))
        _el(mg, "TotalQuantityIssued", _num(sum((ln.quantity for d in movements for ln in d.lines), ZERO)))
        for doc in movements:
            _stock_movement(mg, doc, customer_code.get(doc.customer_id, "Desconhecido"))

    # WorkingDocuments (proformas)
    if workdocs:
        wk = _el(source, "WorkingDocuments")
        _el(wk, "NumberOfEntries", str(len(workdocs)))
        _el(wk, "TotalDebit", _two(ZERO))
        _el(wk, "TotalCredit", _two(sum((_base(d, d.tax_base) for d in workdocs), ZERO)))
        for doc in workdocs:
            _work_document(wk, doc, customer_code.get(doc.customer_id, "Desconhecido"))

    # Payments (recibos de clientes)
    if receipts:
        pm = _el(source, "Payments")
        _el(pm, "NumberOfEntries", str(len(receipts)))
        _el(pm, "TotalDebit", _two(ZERO))
        _el(pm, "TotalCredit", _two(sum((_money(s.amount * (s.exchange_rate or 1)) for s in receipts if s.status != "reversed"), ZERO)))
        for s in receipts:
            _payment(pm, s, customer_code, open_items)

    # PurchaseInvoices (facturas de fornecedor)
    if purchases:
        pi = _el(source, "PurchaseInvoices")
        _el(pi, "NumberOfEntries", str(len(purchases)))
        for inv_doc in purchases:
            _purchase_invoice(pi, inv_doc, supplier_code.get(inv_doc.supplier_id, "Desconhecido"), inv_doc.exchange_rate)

    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
