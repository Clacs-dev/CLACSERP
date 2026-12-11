from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app.models import Company, Currency, ExchangeRate
from app.services import exchange
from tests.conftest import login


def _ctx(client, org):
    h = login(client, org["admin_email"])
    return {**h, "X-Company-Id": org["company_id"]}


def test_currencies_seeded_with_decimal_places(client, org_a):
    ch = _ctx(client, org_a)
    cur = {c["code"]: c for c in client.get("/api/v1/currencies", headers=ch).json()}
    assert {"AOA", "USD", "EUR"} <= set(cur)
    assert cur["AOA"]["decimal_places"] == 2 and cur["AOA"]["symbol"] == "Kz"


def test_create_currency_with_zero_decimals(client, org_a):
    ch = _ctx(client, org_a)
    r = client.post("/api/v1/currencies",
                    json={"code": "JPY", "name": "Iene", "symbol": "¥", "decimal_places": 0}, headers=ch)
    assert r.status_code == 201, r.text
    assert r.json()["decimal_places"] == 0
    codes = {c["code"] for c in client.get("/api/v1/currencies", headers=ch).json()}
    assert "JPY" in codes


def test_exchange_rate_requires_registered_currency(client, org_a):
    ch = _ctx(client, org_a)
    # GBP não está registada → recusa
    r = client.post("/api/v1/exchange-rates", json={"currency": "GBP", "rate": "1000"}, headers=ch)
    assert r.status_code == 422 and r.json()["error"]["code"] == "exchange.currency"
    # depois de registar, a taxa já é aceite
    assert client.post("/api/v1/currencies", json={"code": "GBP", "name": "Libra"}, headers=ch).status_code == 201
    assert client.post("/api/v1/exchange-rates", json={"currency": "GBP", "rate": "1000"}, headers=ch).status_code == 201


def test_cannot_deactivate_base_currency(client, org_a):
    ch = _ctx(client, org_a)
    aoa = next(c for c in client.get("/api/v1/currencies", headers=ch).json() if c["code"] == "AOA")
    r = client.put(f"/api/v1/currencies/{aoa['id']}",
                   json={"code": "AOA", "name": "Kwanza", "symbol": "Kz", "decimal_places": 2, "status": "inactive"},
                   headers=ch)
    assert r.status_code == 422 and r.json()["error"]["code"] == "currencies.base_active"


def test_conversion_honours_base_decimal_places(session_factory, org_a):
    t, c = org_a["tenant_id"], org_a["company_id"]
    with session_factory() as db:
        company = db.get(Company, c)
        assert company.base_currency == "AOA"
        db.add(ExchangeRate(tenant_id=t, company_id=c, currency="USD", base_currency="AOA",
                            rate_date=date(2026, 1, 1), rate=Decimal("650.40")))
        db.flush()
        # base AOA = 2 casas
        assert exchange.convert_to_base(db, company, Decimal("1"), "USD", date(2026, 6, 1)) == Decimal("650.40")
        # base AOA passa a 0 casas → arredonda ao inteiro
        aoa = db.scalar(select(Currency).where(Currency.company_id == c, Currency.code == "AOA"))
        aoa.decimal_places = 0
        db.flush()
        assert exchange.convert_to_base(db, company, Decimal("1"), "USD", date(2026, 6, 1)) == Decimal("650")
