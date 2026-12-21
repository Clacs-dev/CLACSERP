"""Pedidos de cotação, comparação ponderada e ligação à encomenda (doc. mestre §7.3, §17.3 cenário 1)."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.clock import today
from app.models import Quotation
from tests.conftest import login
from tests.test_purchasing import Api, api, setup  # noqa: F401 — fixtures partilhadas

D = Decimal
YEAR = today().year
RFQ = "/purchasing/quotation-requests"
SCORES = {"quality_score": "80", "compliance_score": "80", "history_score": "80"}


def _iso(days=0):
    return (today() + timedelta(days=days)).isoformat()


@pytest.fixture()
def suppliers(api, setup):  # noqa: F811
    two = api.ok("post", "/purchasing/suppliers", {"code": "F002", "legal_name": "Fornecedor Dois, Lda"}, 201)
    return [setup["supplier"]["id"], two["id"]]


def _requisition(api, setup, qty="10"):  # noqa: F811
    req = api.ok("post", "/purchasing/requisitions", {
        "department": "TI", "requester": "Ana",
        "lines": [{"item_id": setup["goods"]["id"], "quantity": qty, "estimated_price": "600", "note": "Preta"}]}, 201)
    api.ok("post", f"/purchasing/requisitions/{req['id']}/submit")
    return api.ok("post", f"/purchasing/requisitions/{req['id']}/decision", {"decision": "approved"})


def _sent(api, setup, supplier_ids, **extra):  # noqa: F811
    body = {"deadline": _iso(10), "supplier_ids": supplier_ids,
            "lines": [{"item_id": setup["goods"]["id"], "quantity": "10"}], **extra}
    rfq = api.ok("post", RFQ, body, 201)
    return api.ok("post", f"{RFQ}/{rfq['id']}/send")


def _quote(api, rfq, supplier_id, price, days=10, code=201, **extra):  # noqa: F811
    r = api.post(f"{RFQ}/{rfq['id']}/quotations", {
        "supplier_id": supplier_id, "delivery_days": days, "warranty_months": 12,
        "lines": [{"request_line_id": rfq["lines"][0]["id"], "unit_price": price}], **extra})
    assert r.status_code == code, r.text
    return r.json()


def _err(response, status, code):
    assert (response.status_code, response.json()["error"]["code"]) == (status, code), response.text


def test_full_cycle_requisition_to_payment(api, setup, suppliers):  # noqa: F811
    """Cenário 1 do §17.3: requisitar, cotar, encomendar, receber parcialmente, facturar e pagar."""
    req = _requisition(api, setup)
    rfq = api.ok("post", RFQ, {"requisition_id": req["id"], "deadline": _iso(10), "supplier_ids": suppliers}, 201)
    assert rfq["status"] == "draft" and rfq["doc_number"] is None
    assert D(rfq["lines"][0]["quantity"]) == 10 and rfq["lines"][0]["specification"] == "Preta"

    rfq = api.ok("post", f"{RFQ}/{rfq['id']}/send")
    assert rfq["status"] == "sent" and rfq["doc_number"] == f"PCT A{YEAR}/1"
    assert api.ok("post", f"{RFQ}/{rfq['id']}/send")["number"] == 1  # idempotente

    _quote(api, rfq, suppliers[0], "600")
    assert api.ok("get", f"{RFQ}/{rfq['id']}")["status"] == "responding"
    best = _quote(api, rfq, suppliers[1], "500", days=7, payment_terms_days=45)
    assert best["total"] == "5700.00"
    assert api.ok("get", f"{RFQ}/{rfq['id']}")["status"] == "received"

    comparison = api.ok("get", f"{RFQ}/{rfq['id']}/comparison")
    assert comparison["recommended_quotation_id"] == best["id"]
    assert comparison["average_net_base"] == "5500.00" and comparison["saving_vs_average"] == "500.00"

    api.ok("post", f"/purchasing/quotations/{best['id']}/select", {})
    order = api.ok("post", f"{RFQ}/{rfq['id']}/order", {"warehouse_id": setup["principal"]}, 201)
    assert order["supplier_id"] == suppliers[1] and order["quotation_id"] == best["id"]
    assert order["requisition_id"] == req["id"] and order["total"] == "5700.00"
    assert order["payment_terms_days"] == 45 and order["expected_date"] == _iso(7)
    assert api.ok("get", f"/purchasing/requisitions/{req['id']}")["status"] == "converted"
    assert api.ok("get", f"{RFQ}/{rfq['id']}")["status"] == "closed"

    order = api.ok("post", f"/purchasing/orders/{order['id']}/issue")
    receipt = api.ok("post", f"/purchasing/orders/{order['id']}/receipts",
                     {"lines": [{"order_line_id": order["lines"][0]["id"], "quantity": "4"}]}, 201)
    api.ok("post", f"/purchasing/receipts/{receipt['id']}/confirm")
    invoice = api.ok("post", "/purchasing/invoices", {
        "supplier_id": suppliers[1], "supplier_invoice_number": "F-1", "order_id": order["id"],
        "lines": [{"item_id": setup["goods"]["id"], "quantity": "4", "unit_price": "500"}]}, 201)
    api.ok("post", f"/purchasing/invoices/{invoice['id']}/validate")

    item = api.ok("get", f"/accounts/open-items?party_id={suppliers[1]}")["items"][0]
    assert D(item["original_amount"]) == 2280
    api.ok("post", "/accounts/payments", {"party_id": suppliers[1], "amount": "2280", "method": "transfer",
                                          "allocations": [{"open_item_id": item["id"], "amount": "2280"}]}, 201)
    assert api.ok("get", f"/accounts/open-items?party_id={suppliers[1]}")["total"] == 0  # liquidada

    line = api.ok("get", f"/purchasing/orders/{order['id']}")["lines"][0]
    assert (D(line["qty_received"]), D(line["qty_invoiced"])) == (4, 4)
    stock = api.ok("get", f"/inventory/stock?warehouse_id={setup['principal']}&item_id={setup['goods']['id']}")
    assert D(stock[0]["quantity"]) == 4 and D(stock[0]["avg_cost"]) == 500


def test_weighted_scores_and_ranking(api, setup, suppliers):  # noqa: F811
    rfq = _sent(api, setup, suppliers)
    cheap = _quote(api, rfq, suppliers[0], "500", days=19, warranty_months=6)
    fast = _quote(api, rfq, suppliers[1], "625", days=9, warranty_months=12)
    before = api.ok("get", f"{RFQ}/{rfq['id']}/comparison")["quotations"]
    assert all(r["missing_scores"] == ["quality", "compliance", "history"] for r in before)

    api.ok("post", f"/purchasing/quotations/{cheap['id']}/scores", {**SCORES, "quality_score": "50"})
    api.ok("post", f"/purchasing/quotations/{fast['id']}/scores", SCORES)
    result = api.ok("get", f"{RFQ}/{rfq['id']}/comparison")
    assert result["status"] == "in_analysis"
    rows = {r["quotation_id"]: r for r in result["quotations"]}
    # barata: 100*.5 + 50*.15 + 50*.1 + 50*.1 + 80*.1 + 80*.05 | rápida: 80*.5 + 100*.15 + 100*.1 + 80*.25
    assert (rows[cheap["id"]]["weighted_score"], rows[fast["id"]]["weighted_score"]) == ("79.50", "85.00")
    assert rows[fast["id"]]["rank"] == 1 and result["recommended_quotation_id"] == fast["id"]
    # a recomendada é mais cara do que a média: a poupança é negativa e isso tem de se ver
    assert result["saving_vs_average"] == "-625.00"


def test_choosing_another_requires_reason(api, setup, suppliers):  # noqa: F811
    rfq = _sent(api, setup, suppliers)
    winner = _quote(api, rfq, suppliers[0], "500")
    other = _quote(api, rfq, suppliers[1], "900")
    url = f"/purchasing/quotations/{other['id']}/select"
    _err(api.post(url, {}), 422, "purchasing.selection_reason")
    _err(api.post(url, {"reason": "  "}), 422, "purchasing.selection_reason")
    assert api.ok("post", url, {"reason": "Único com assistência local"})["status"] == "selected"
    quotes = {q["id"]: q["status"] for q in api.ok("get", f"{RFQ}/{rfq['id']}/quotations")}
    assert quotes == {other["id"]: "selected", winner["id"]: "rejected"}
    # depois da selecção, as propostas ficam fechadas
    _err(api.post(f"/purchasing/quotations/{winner['id']}/select", {}), 409, "purchasing.rfq_state")
    _err(api.post(f"/purchasing/quotations/{winner['id']}/scores", SCORES), 409, "purchasing.rfq_state")


def test_incomplete_and_expired_are_not_eligible(api, setup, suppliers, session_factory):  # noqa: F811
    second = api.ok("post", "/items", {"code": "A002", "description": "Mesa", "unit_id": setup["goods"]["unit_id"],
                                       "tax_code_id": setup["taxes"]["IVA14"], "sale_price": "10"}, 201)
    rfq = _sent(api, setup, suppliers, lines=[{"item_id": setup["goods"]["id"], "quantity": "10"},
                                              {"item_id": second["id"], "quantity": "1"}])
    partial = _quote(api, rfq, suppliers[0], "1")  # só cota a primeira linha: não pode ganhar pelo preço
    full = _quote(api, rfq, suppliers[1], "700", valid_until=_iso(5), lines=[
        {"request_line_id": ln["id"], "unit_price": "700"} for ln in rfq["lines"]])
    result = api.ok("get", f"{RFQ}/{rfq['id']}/comparison")
    assert result["recommended_quotation_id"] == full["id"]
    assert result["quotations"][-1]["problems"] == ["incomplete"] and result["quotations"][-1]["rank"] is None
    _err(api.post(f"/purchasing/quotations/{partial['id']}/select", {"reason": "x"}), 409, "purchasing.quotation_not_eligible")

    with session_factory() as db:
        db.get(Quotation, full["id"]).valid_until = today() - timedelta(days=1)
        db.commit()
    result = api.ok("get", f"{RFQ}/{rfq['id']}/comparison")
    assert result["recommended_quotation_id"] is None and result["saving_vs_average"] is None
    _err(api.post(f"/purchasing/quotations/{full['id']}/select", {"reason": "x"}), 409, "purchasing.quotation_not_eligible")


def test_foreign_currency_is_compared_in_base(api, setup, suppliers):  # noqa: F811
    rfq = _sent(api, setup, suppliers)
    url = f"{RFQ}/{rfq['id']}/quotations"
    body = {"supplier_id": suppliers[0], "currency": "USD", "delivery_days": 10,
            "lines": [{"request_line_id": rfq["lines"][0]["id"], "unit_price": "1"}]}
    _err(api.post(url, body), 422, "exchange.not_found")  # sem taxa registada não se compara
    api.ok("post", "/exchange-rates", {"currency": "USD", "rate": "900", "rate_date": _iso()})
    api.ok("post", url, body, 201)
    local = _quote(api, rfq, suppliers[1], "800")
    result = api.ok("get", f"{RFQ}/{rfq['id']}/comparison")
    assert sorted(D(r["net_total_base"]) for r in result["quotations"]) == [8000, 9000]
    assert result["recommended_quotation_id"] == local["id"]


def test_revise_quotation_replaces_lines(api, setup, suppliers):  # noqa: F811
    rfq = _sent(api, setup, suppliers)
    quote = _quote(api, rfq, suppliers[0], "600")
    _err(api.post(f"{RFQ}/{rfq['id']}/quotations", {"supplier_id": suppliers[0], "delivery_days": 1, "lines": [
        {"request_line_id": rfq["lines"][0]["id"], "unit_price": "1"}]}), 409, "purchasing.quotation_exists")
    r = api.c.put(f"/api/v1/purchasing/quotations/{quote['id']}", headers=api.h, json={
        "delivery_days": 5, "lines": [{"request_line_id": rfq["lines"][0]["id"], "unit_price": "550", "discount_pct": "10"}]})
    assert r.status_code == 200, r.text
    assert r.json()["tax_base"] == "4950.00" and len(r.json()["lines"]) == 1


def test_invitations_and_declines(api, setup, suppliers):  # noqa: F811
    draft = api.ok("post", RFQ, {"deadline": _iso(1), "lines": [{"item_id": setup["goods"]["id"], "quantity": "1"}]}, 201)
    _err(api.post(f"{RFQ}/{draft['id']}/send"), 422, "purchasing.rfq_no_suppliers")
    api.ok("post", f"{RFQ}/{draft['id']}/suppliers", {"supplier_id": suppliers[0]})
    _err(api.post(f"{RFQ}/{draft['id']}/suppliers", {"supplier_id": suppliers[0]}), 409, "purchasing.rfq_supplier_exists")
    rfq = api.ok("post", f"{RFQ}/{draft['id']}/send")
    _quote(api, rfq, suppliers[1], "1", code=422)  # não convidado
    declined = api.ok("post", f"{RFQ}/{rfq['id']}/decline", {"supplier_id": suppliers[0], "reason": "Sem stock"})
    assert declined["status"] == "received" and declined["suppliers"][0]["status"] == "declined"
    assert api.ok("get", f"{RFQ}/{rfq['id']}/comparison")["quotations"] == []
    assert api.ok("post", f"{RFQ}/{rfq['id']}/close", {"reason": "Sem propostas"})["status"] == "closed"
    _err(api.post(f"{RFQ}/{rfq['id']}/order", {"warehouse_id": setup["principal"]}), 409, "purchasing.rfq_not_selected")


def test_one_active_order_per_quotation(api, setup, suppliers):  # noqa: F811
    rfq = _sent(api, setup, suppliers)
    url = f"{RFQ}/{rfq['id']}/order"
    quote = _quote(api, rfq, suppliers[0], "600")
    _err(api.post(url, {"warehouse_id": setup["principal"]}), 409, "purchasing.rfq_not_selected")
    api.ok("post", f"/purchasing/quotations/{quote['id']}/select", {})
    order = api.ok("post", url, {"warehouse_id": setup["principal"]}, 201)
    _err(api.post(url, {"warehouse_id": setup["principal"]}), 409, "purchasing.rfq_ordered")
    api.ok("post", f"/purchasing/orders/{order['id']}/cancel", {"reason": "Erro"})
    api.ok("post", url, {"warehouse_id": setup["principal"]}, 201)


def test_validations(api, setup, suppliers):  # noqa: F811
    lines = [{"item_id": setup["goods"]["id"], "quantity": "1"}]
    assert api.post(RFQ, {"deadline": _iso(1), "lines": lines, "weights": {"price": "90"}}).status_code == 422
    _err(api.post(RFQ, {"deadline": _iso(-1), "lines": lines}), 422, "purchasing.rfq_deadline")
    _err(api.post(RFQ, {"deadline": _iso(1)}), 422, "purchasing.no_lines")
    req = api.ok("post", "/purchasing/requisitions", {"department": "TI", "requester": "Ana", "lines": lines}, 201)
    _err(api.post(RFQ, {"deadline": _iso(1), "requisition_id": req["id"]}), 422, "purchasing.req_not_approved")


def test_isolated_between_companies(api, setup, suppliers, client, org_b):  # noqa: F811
    rfq = _sent(api, setup, suppliers)
    quote = _quote(api, rfq, suppliers[0], "600")
    other = Api(client, {**login(client, org_b["admin_email"]), "X-Company-Id": org_b["company_id"]})
    assert other.get(f"{RFQ}/{rfq['id']}").status_code == 404
    assert other.get(f"{RFQ}/{rfq['id']}/comparison").status_code == 404
    assert other.post(f"/purchasing/quotations/{quote['id']}/select", {}).status_code == 404
    assert other.ok("get", RFQ)["total"] == 0
