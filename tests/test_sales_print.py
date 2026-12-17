"""Impressão legal de documentos de venda (PDF com menções obrigatórias + QR)."""

import io

import pytest
from pypdf import PdfReader

from app.core.clock import today
from app.models import Company
from tests.conftest import PASSWORD, login

YEAR = today().year


class Api:
    def __init__(self, client, headers):
        self.c, self.h = client, headers

    def get(self, url):
        return self.c.get(f"/api/v1{url}", headers=self.h)

    def post(self, url, json=None):
        return self.c.post(f"/api/v1{url}", json=json, headers=self.h)

    def ok(self, method, url, json=None, code=None):
        r = self.post(url, json) if method == "post" else self.get(url)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


@pytest.fixture()
def api(client, org_a, session_factory):
    with session_factory() as db:
        c = db.get(Company, org_a["company_id"])
        c.nif, c.address, c.city = "5000000000", "Av. Central 10", "Luanda"
        db.commit()
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


@pytest.fixture()
def setup(api):
    taxes = {t["code"]: t["id"] for t in api.ok("get", "/tax-codes")}
    units = {u["code"]: u["id"] for u in api.ok("get", "/units")}
    goods = api.ok("post", "/items", {"code": "A001", "description": "Cadeira", "unit_id": units["UN"],
                                      "tax_code_id": taxes["IVA14"], "sale_price": "1000"})
    service = api.ok("post", "/items", {"code": "S001", "description": "Montagem", "item_type": "service",
                                        "unit_id": units["H"], "tax_code_id": taxes["ISE"], "sale_price": "500"})
    customer = api.ok("post", "/customers", {"code": "C001", "name": "Cliente Um, Lda", "nif": "5417000000",
                                             "address": "Rua 1", "city": "Luanda", "payment_terms_days": 30})
    ft = api.ok("post", "/series", {"doc_type": "FT", "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
    return {"goods": goods, "service": service, "customer": customer, "ft": ft}


def _pdf_text(content: bytes) -> str:
    assert content[:5] == b"%PDF-"
    return "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(content)).pages)


def test_invoice_pdf_has_legal_mentions(api, setup):
    doc = api.ok("post", "/sales/documents", {
        "doc_type": "FT", "series_id": setup["ft"], "customer_id": setup["customer"]["id"],
        "lines": [{"item_id": setup["goods"]["id"], "quantity": "5"},
                  {"item_id": setup["service"]["id"], "quantity": "1"}]}, 201)
    issued = api.ok("post", f"/sales/documents/{doc['id']}/issue")

    r = api.get(f"/sales/documents/{doc['id']}/pdf")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/pdf"
    text = _pdf_text(r.content)
    assert issued["doc_number"].replace(" ", "") in text.replace(" ", "")   # nº do documento
    assert "5000000000" in text        # NIF do emitente
    assert "5417000000" in text        # NIF do adquirente
    assert "Processado por programa validado" in text
    assert "5.700" in text.replace(",", ".") or "5700" in text.replace(".", "").replace(",", "")


def test_draft_pdf_marked_without_fiscal_value(api, setup):
    doc = api.ok("post", "/sales/documents", {
        "doc_type": "FT", "series_id": setup["ft"], "customer_id": setup["customer"]["id"],
        "lines": [{"item_id": setup["goods"]["id"], "quantity": "1"}]}, 201)
    r = api.get(f"/sales/documents/{doc['id']}/pdf")
    assert r.status_code == 200
    text = _pdf_text(r.content)
    assert "SEM VALOR FISCAL" in text


def test_reprint_marks_second_via(api, setup):
    """DP 292/18, art. 8.º, n.º 5: a reimpressão leva «2.ª via, em conformidade com o original»."""
    doc = api.ok("post", "/sales/documents", {
        "doc_type": "FT", "series_id": setup["ft"], "customer_id": setup["customer"]["id"],
        "lines": [{"item_id": setup["goods"]["id"], "quantity": "1"}]}, 201)
    api.ok("post", f"/sales/documents/{doc['id']}/issue")
    first = _pdf_text(api.get(f"/sales/documents/{doc['id']}/pdf").content)
    assert "conformidade com o original" not in first
    assert "Local de fornecimento" in first  # art. 11.º, n.º 1, g)
    second = _pdf_text(api.get(f"/sales/documents/{doc['id']}/pdf").content)
    assert "conformidade com o original" in second


def test_foreign_currency_shows_national_counter_value(api, setup):
    """DP 292/18, art. 11.º, n.º 1, d): factura em moeda estrangeira mostra o contravalor em AOA."""
    doc = api.ok("post", "/sales/documents", {
        "doc_type": "FT", "series_id": setup["ft"], "customer_id": setup["customer"]["id"],
        "currency": "USD", "exchange_rate": "830",
        "lines": [{"item_id": setup["goods"]["id"], "quantity": "1"}]}, 201)
    api.ok("post", f"/sales/documents/{doc['id']}/issue")
    text = _pdf_text(api.get(f"/sales/documents/{doc['id']}/pdf").content)
    assert "AOA" in text and "mbio" in text  # "câmbio"
    assert "830000" in text.replace(".", "").replace(",", "").replace(" ", "")  # 1000 * 830


def test_credit_note_shows_rectification(api, setup):
    """DP 292/18, art. 9.º, n.º 5: a NC refere a anulação/rectificação e o documento rectificado."""
    nc_series = api.ok("post", "/series", {"doc_type": "NC", "code": "A", "fiscal_year": YEAR, "is_default": True})["id"]
    doc = api.ok("post", "/sales/documents", {
        "doc_type": "FT", "series_id": setup["ft"], "customer_id": setup["customer"]["id"],
        "lines": [{"item_id": setup["goods"]["id"], "quantity": "2"}]}, 201)
    issued = api.ok("post", f"/sales/documents/{doc['id']}/issue")
    nc = api.ok("post", f"/sales/documents/{doc['id']}/convert",
                {"target_type": "NC", "series_id": nc_series, "reason": "Devolução de mercadoria"}, 201)
    api.ok("post", f"/sales/documents/{nc['id']}/issue")
    text = _pdf_text(api.get(f"/sales/documents/{nc['id']}/pdf").content)
    assert "anula" in text.lower()  # "anulação ou rectificação"
    assert issued["doc_number"].replace(" ", "") in text.replace(" ", "")
