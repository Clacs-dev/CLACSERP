import types

import pytest
from sqlalchemy import select

from app.core.clock import today
from app.core.errors import AppError
from app.models import AccountingPeriod, Company, Journal, JournalEntry, User
from app.services import fiscalyear as fy_svc
from tests.conftest import login

YEAR = today().year
NEXT = YEAR + 1
MONTH_CODE = f"{today().year}-{today().month:02d}"


class Api:
    def __init__(self, client, headers):
        self.c, self.h = client, headers

    def get(self, u):
        return self.c.get(f"/api/v1{u}", headers=self.h)

    def post(self, u, j=None):
        return self.c.post(f"/api/v1{u}", json=j, headers=self.h)

    def ok(self, method, u, j=None, code=None):
        r = self.get(u) if method == "get" else self.post(u, j)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


@pytest.fixture()
def api(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


@pytest.fixture()
def book(api):
    acc = {a["code"]: a["id"] for a in api.ok("get", "/accounting/accounts")}
    jrn = {j["code"]: j["id"] for j in api.ok("get", "/accounting/journals")}
    return acc, jrn


def _post_today(api, acc, jrn):
    e = api.ok("post", "/accounting/entries", {"journal_id": jrn["OD"], "description": "T", "lines": [
        {"account_id": acc["12"], "debit": "100"}, {"account_id": acc["71"], "credit": "100"}]}, 201)
    return api.post(f"/accounting/entries/{e['id']}/post")


def test_company_is_seeded_with_concrete_exercise(api):
    """A empresa já arranca com o exercício concreto do ano e os 12 períodos mensais."""
    years = api.ok("get", "/accounting/fiscal-years")
    fy = next(f for f in years if f["code"] == str(YEAR))
    assert fy["status"] == "open"
    periods = api.ok("get", f"/accounting/fiscal-years/{fy['id']}/periods")
    assert len(periods) == 12
    assert {p["code"] for p in periods} == {f"{YEAR}-{m:02d}" for m in range(1, 13)}


def test_create_generates_twelve_periods(api):
    fy = api.ok("post", "/accounting/fiscal-years", {"year": NEXT}, 201)
    assert fy["code"] == str(NEXT) and fy["status"] == "open"
    assert fy["start_date"] == f"{NEXT}-01-01" and fy["end_date"] == f"{NEXT}-12-31"

    periods = api.ok("get", f"/accounting/fiscal-years/{fy['id']}/periods")
    assert len(periods) == 12
    assert {p["code"] for p in periods} == {f"{NEXT}-{m:02d}" for m in range(1, 13)}
    assert all(p["status"] == "open" and p["fiscal_year_id"] == fy["id"] for p in periods)

    # exercício corrente (semeado) + próximo = 24 períodos mensais
    assert len(api.ok("get", "/accounting/periods")) == 24


def test_duplicate_year_is_409(api):
    # o ano corrente já foi semeado no arranque
    assert api.post("/accounting/fiscal-years", {"year": YEAR}).status_code == 409


def test_create_blocked_when_overlapping_period_has_entries(session_factory, org_a):
    """Período avulso (legado, não ligado) com lançamentos impede recriar o exercício."""
    t, c = org_a["tenant_id"], org_a["company_id"]
    from datetime import date
    with session_factory() as db:
        company = db.get(Company, c)
        user = db.scalar(select(User).where(User.tenant_id == t, User.is_tenant_admin.is_(True)))
        db.add(AccountingPeriod(tenant_id=t, company_id=c, code=str(NEXT),
                                start_date=date(NEXT, 1, 1), end_date=date(NEXT, 12, 31), status="open"))
        jrn = db.scalar(select(Journal).where(Journal.company_id == c))
        db.add(JournalEntry(tenant_id=t, company_id=c, journal_id=jrn.id, entry_date=date(NEXT, 6, 1)))
        db.flush()
        ctx = types.SimpleNamespace(company=company, user=user)
        with pytest.raises(AppError) as ei:
            fy_svc.create_fiscal_year(db, ctx, NEXT)
        assert ei.value.code == "accounting.period_overlap"


def test_closed_year_blocks_posting_and_is_authoritative(api, book):
    acc, jrn = book
    years = api.ok("get", "/accounting/fiscal-years")
    fy = next(f for f in years if f["code"] == str(YEAR))
    assert _post_today(api, acc, jrn).status_code == 200  # exercício aberto

    api.ok("post", f"/accounting/fiscal-years/{fy['id']}/close")
    periods = api.ok("get", f"/accounting/fiscal-years/{fy['id']}/periods")
    assert all(p["status"] == "closed" for p in periods)
    assert _post_today(api, acc, jrn).status_code == 409  # período fechado

    # reabrir só o período do mês: fica aberto, mas o exercício continua fechado -> bloqueia na mesma
    pid = next(p["id"] for p in periods if p["code"] == MONTH_CODE)
    api.ok("post", f"/accounting/periods/{pid}/reopen")
    r = _post_today(api, acc, jrn)
    assert r.status_code == 409 and r.json()["error"]["code"] == "accounting.fiscal_year_closed"

    # reabrir o exercício volta a permitir
    api.ok("post", f"/accounting/fiscal-years/{fy['id']}/reopen")
    assert _post_today(api, acc, jrn).status_code == 200
