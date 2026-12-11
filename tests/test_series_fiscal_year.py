from datetime import date

import pytest

from app.core.clock import today
from app.core.errors import AppError
from app.models import DocumentSeries, FiscalYear
from app.services import series as series_svc
from tests.conftest import login

YEAR = today().year
NEXT = YEAR + 1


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


def _fy(api, year):
    return next((f for f in api.ok("get", "/accounting/fiscal-years") if f["code"] == str(year)), None)


def test_new_series_links_to_seeded_fiscal_year(api):
    fy = _fy(api, YEAR)  # semeado no arranque da empresa
    s = api.ok("post", "/series", {"doc_type": "FT", "code": "A", "fiscal_year": YEAR, "is_default": True}, 201)
    assert s["fiscal_year_id"] == fy["id"]


def test_existing_series_backfilled_when_year_created(api):
    s = api.ok("post", "/series", {"doc_type": "FT", "code": "A", "fiscal_year": NEXT, "is_default": True}, 201)
    assert s["fiscal_year_id"] is None  # ainda não existe exercício para NEXT
    fy = api.ok("post", "/accounting/fiscal-years", {"year": NEXT}, 201)
    again = next(x for x in api.ok("get", "/series") if x["id"] == s["id"])
    assert again["fiscal_year_id"] == fy["id"]


def test_cannot_open_series_in_closed_year(api):
    fy = _fy(api, YEAR)
    api.ok("post", f"/accounting/fiscal-years/{fy['id']}/close")
    r = api.post("/series", {"doc_type": "FT", "code": "A", "fiscal_year": YEAR, "is_default": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "series.fiscal_year_closed"


def test_allocate_number_blocked_when_year_closed(session_factory, org_a):
    t, c = org_a["tenant_id"], org_a["company_id"]
    with session_factory() as db:
        fy = FiscalYear(tenant_id=t, company_id=c, code=str(NEXT), name="Ex",
                        start_date=date(NEXT, 1, 1), end_date=date(NEXT, 12, 31), status="closed")
        db.add(fy)
        db.flush()
        s = DocumentSeries(tenant_id=t, company_id=c, doc_type="FT", code="A", fiscal_year=NEXT,
                           fiscal_year_id=fy.id, status="open")
        db.add(s)
        db.flush()

        with pytest.raises(AppError) as ei:
            series_svc.allocate_number(db, s.id, c)
        assert ei.value.code == "series.fiscal_year_closed"

        # reaberto o exercício, a numeração volta a correr
        fy.status = "open"
        db.flush()
        alloc = series_svc.allocate_number(db, s.id, c)
        assert alloc.number == 1
