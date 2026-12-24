"""Relatórios configuráveis: listagens, totais, moedas, formatos e permissões."""

import io
from datetime import date
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app.core.clock import today
from app.models import SalesDocument
from app.services import reports
from tests.conftest import PASSWORD, login
from tests.test_accounts import Api, _issue_ft, api, base  # noqa: F401

D = Decimal


def _spec(**definition):
    return {"dataset": definition.pop("dataset", "sales"), "definition": definition}


def _run(api, code=200, **definition):  # noqa: F811
    r = api.post("/reports/run", _spec(**definition))
    assert r.status_code == code, r.text
    return r.json()


@pytest.fixture()
def sold(api, base, session_factory):  # noqa: F811
    """Duas facturas em kwanzas e uma em dólares a 900."""
    _issue_ft(api, base)
    _issue_ft(api, base, qty="1")
    usd = _issue_ft(api, base, qty="2", price="10")
    with session_factory() as db:
        doc = db.get(SalesDocument, usd["id"])
        doc.currency, doc.exchange_rate = "USD", D(900)
        db.commit()


def test_all_datasets_run_in_full(api, sold):  # noqa: F811
    found = api.ok("get", "/reports/datasets")
    assert {d["code"] for d in found} == set(reports.DATASETS)
    for d in found:
        assert len(_run(api, dataset=d["code"])["columns"]) == len(d["fields"])


def test_listing_columns_filters_and_order(api, sold):  # noqa: F811
    out = _run(api, columns=["customer_name", "total"], sort=[{"field": "total", "direction": "desc"}],
               filters=[{"field": "issue_date", "op": "period", "value": "this_month"},
                        {"field": "customer_name", "op": "contains", "value": "CLIENTE um"},
                        {"field": "total", "op": "gte", "value": "1000"}])
    assert [r["total"] for r in out["rows"]] == ["11400.00", "1140.00"] and out["total"] == 2
    assert [c["label"] for c in out["columns"]] == ["Cliente", "Total"]
    page = api.c.post("/api/v1/reports/run?limit=1&offset=1", json=_spec(columns=["total"], sort=[{"field": "total"}]), headers=api.h)
    assert page.json()["rows"] == [{"total": "1140.00"}] and page.json()["total"] == 3


def test_totals_by_group_in_base_currency(api, sold):  # noqa: F811
    out = _run(api, group_by=["customer_name", "issue_date:month"],
               totals=[{"function": "sum", "field": "sales_value"}, {"function": "count"}])
    assert out["rows"] == [{"customer_name": "Cliente Um, Lda", "issue_date:month": today().strftime("%Y-%m"),
                            "sum_sales_value": "33060.00", "count": "3"}]  # 11400 + 1140 + 22,80 x 900


def test_credit_note_subtracts_from_sales(api, base, session_factory):  # noqa: F811
    _issue_ft(api, base)
    with session_factory() as db:  # a mesma factura vista como nota de crédito, e depois anulada
        doc = db.query(SalesDocument).one()
        doc.doc_type = "NC"
        db.commit()
        total = {"totals": [{"function": "sum", "field": "sales_net_value"}]}
        assert _run(api, **total)["rows"] == [{"sum_sales_net_value": "-10000.00"}]
        assert _run(api, dataset="sales_lines", totals=[{"function": "sum", "field": "sold_quantity"}])["rows"] == [
            {"sum_sold_quantity": "-10.0000"}]
        doc.status = "cancelled"
        db.commit()
    assert D(_run(api, **total)["rows"][0]["sum_sales_net_value"]) == 0


def test_different_currencies_are_never_added(api, sold):  # noqa: F811
    total = [{"function": "sum", "field": "total"}]
    assert _run(api, 422, totals=total)["error"]["field"] == "totals"
    assert _run(api, 422, totals=total, filters=[{"field": "currency", "op": "in", "value": ["USD", "AOA"]}])
    by = _run(api, group_by=["currency"], totals=total)["rows"]
    assert [(r["currency"], r["sum_total"]) for r in by] == [("AOA", "12540.00"), ("USD", "22.80")]
    one = _run(api, totals=total, filters=[{"field": "currency", "op": "eq", "value": "USD"}])
    assert one["rows"] == [{"sum_total": "22.80"}]


@pytest.mark.parametrize("bad", [
    {"dataset": "users"}, {"columns": ["password"]}, {"columns": ["total", "total"]},
    {"columns": ["total"], "group_by": ["currency"]}, {"group_by": ["customer_name:month"]},
    {"totals": [{"function": "sum", "field": "customer_name"}]}, {"totals": [{"function": "sum"}]},
    {"filters": [{"field": "total", "op": "gte", "value": "abc"}]}, {"filters": [{"field": "total", "op": "eq", "value": "NaN"}]},
    {"filters": [{"field": "issue_date", "op": "gte", "value": "31/12/2025"}]},
    {"filters": [{"field": "issue_date", "op": "period", "value": "last_days"}]},
    {"filters": [{"field": "status", "op": "in", "value": "issued"}]}, {"filters": [{"field": "status", "op": "eq"}]},
    {"filters": [{"field": "currency", "op": "in", "value": "AOA"}], "totals": [{"function": "sum", "field": "total"}]},
    {"columns": ["total"], "sort": [{"field": "status"}]},
])
def test_bad_definitions_are_explained(api, bad):  # noqa: F811
    assert _run(api, 422, **bad)["error"]["message"]


def test_relative_periods(monkeypatch):
    monkeypatch.setattr(reports, "today", lambda: date(2026, 1, 31))
    expected = {"this_month": (date(2026, 1, 1), date(2026, 1, 31)), "last_month": (date(2025, 12, 1), date(2025, 12, 31)),
                "this_quarter": (date(2026, 1, 1), date(2026, 3, 31)), "last_year": (date(2025, 1, 1), date(2025, 12, 31)),
                "this_week": (date(2026, 1, 26), date(2026, 2, 1)), "today": (date(2026, 1, 31), date(2026, 1, 31))}
    for name, dates in expected.items():
        assert reports.period(name) == dates
    assert reports.period("last_days", 31) == (date(2026, 1, 1), date(2026, 1, 31))


def test_csv_and_excel(api, base):  # noqa: F811
    api.ok("post", "/customers", {"code": "C002", "name": "=1+1"}, 201)
    spec = _spec(dataset="customers", columns=["code", "name", "credit_limit"])
    csv_ = api.c.post("/api/v1/reports/run?format=csv", json=spec, headers=api.h)
    assert csv_.content.decode("utf-8-sig").splitlines()[2] == "C002;'=1+1;0.00"
    xlsx = api.c.post("/api/v1/reports/run?format=xlsx", json=spec, headers=api.h)
    rows = list(load_workbook(io.BytesIO(xlsx.content)).active.iter_rows())
    assert [c.value for c in rows[0]] == ["Código", "Nome", "Limite de crédito"]
    assert rows[2][1].value == "=1+1" and rows[2][1].data_type == "s" and rows[2][2].value == 0


def test_row_limit(api, sold, monkeypatch):  # noqa: F811
    monkeypatch.setattr(reports, "MAX_SCAN", 2)
    assert _run(api, 422)["error"]["code"] == "reports.too_many_rows"


def test_saved_reports_sharing_and_permissions(api, client, org_a, org_b):  # noqa: F811
    body = {"name": "Vendas", **_spec(group_by=["currency"], totals=[{"function": "count"}])}
    mine = api.ok("post", "/reports", body, 201)
    assert api.post("/reports", body).status_code == 409
    assert api.post("/reports", {**body, "name": "Mau", **_spec(columns=["nada"])}).status_code == 422
    assert api.ok("get", f"/reports/{mine['id']}/run")["rows"] == []

    uid = api.ok("post", "/users", {"email": "op@orga.example.com", "full_name": "Op", "password": PASSWORD}, 201)["id"]
    role = api.ok("post", "/roles", {"code": "rel", "name": "Relatórios", "permissions": [
        "bi.read", "bi.reports.write", "masterdata.customers.read"]}, 201)
    api.ok("post", f"/users/{uid}/assignments", {"company_id": org_a["company_id"], "role_id": role["id"]}, 201)
    op = Api(client, {**login(client, "op@orga.example.com"), "X-Company-Id": org_a["company_id"]})
    url = f"/api/v1/reports/{mine['id']}"
    assert op.get(f"/reports/{mine['id']}").status_code == 404  # privado
    client.put(url, json={**body, "shared": True}, headers=api.h)
    assert op.ok("get", "/reports") == []  # partilhado, mas sem acesso às vendas
    assert op.get(f"/reports/{mine['id']}/run").status_code == 403
    assert _run(op, 403)["error"]["code"] == "auth.forbidden"
    assert [d["code"] for d in op.ok("get", "/reports/datasets")] == ["customers"]
    assert client.delete(url, headers=op.h).status_code == 403
    _run(op, dataset="customers")

    other = Api(client, {**login(client, org_b["admin_email"]), "X-Company-Id": org_b["company_id"]})
    assert other.get(f"/reports/{mine['id']}").status_code == 404 and _run(other)["rows"] == []
    assert client.delete(url, headers=api.h).status_code == 204
