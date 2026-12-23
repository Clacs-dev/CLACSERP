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
def staff(api):
    emp = api.ok("post", "/hr/employees", {"code": "E001", "full_name": "Ana Paula", "base_salary": "100000",
                                           "department": "TI", "position": "Programadora"}, 201)
    subsidio = api.ok("post", "/hr/components", {"code": "SUB", "name": "Subsídio", "kind": "earning",
                                                "method": "fixed", "value": "20000"}, 201)
    inss = api.ok("post", "/hr/components", {"code": "INSS", "name": "Segurança social", "kind": "deduction",
                                            "method": "percent_base", "value": "3"}, 201)
    api.ok("put", f"/hr/employees/{emp['id']}/components",
           {"components": [{"component_id": subsidio["id"]}, {"component_id": inss["id"]}]})
    return {"emp": emp, "subsidio": subsidio, "inss": inss}


def test_employee_crud(api):
    api.ok("post", "/hr/employees", {"code": "E001", "full_name": "Ana Paula", "base_salary": "90000"}, 201)
    assert api.post("/hr/employees", {"code": "E001", "full_name": "Outro"}).status_code == 409
    found = api.ok("get", "/hr/employees?q=ana")
    assert found["total"] == 1


def test_payroll_computes_gross_deductions_net(api, staff):
    run = api.ok("post", "/hr/payroll-runs", {"year": YEAR, "month": 6}, 201)
    assert run["status"] == "draft" and len(run["payslips"]) == 1
    slip = run["payslips"][0]
    assert D(slip["gross"]) == D("120000") and D(slip["deductions"]) == D("3000") and D(slip["net"]) == D("117000")
    assert (D(run["total_gross"]), D(run["total_net"])) == (D("120000"), D("117000"))
    kinds = {l["code"]: l["kind"] for l in slip["lines"]}
    assert kinds == {"BASE": "base", "SUB": "earning", "INSS": "deduction"}


def test_payroll_lifecycle_and_duplicate(api, staff):
    run = api.ok("post", "/hr/payroll-runs", {"year": YEAR, "month": 7}, 201)
    assert api.post("/hr/payroll-runs", {"year": YEAR, "month": 7}).status_code == 409  # já existe
    api.ok("post", f"/hr/payroll-runs/{run['id']}/approve")
    api.ok("post", f"/hr/payroll-runs/{run['id']}/close")
    assert api.post(f"/hr/payroll-runs/{run['id']}/cancel", {"reason": "x"}).status_code == 409  # fechado


def test_payroll_without_employees(api):
    r = api.post("/hr/payroll-runs", {"year": YEAR, "month": 8})
    assert r.status_code == 422 and r.json()["error"]["code"] == "hr.no_employees"


def test_payslip_pdf(api, staff):
    import io

    from pypdf import PdfReader

    run = api.ok("post", "/hr/payroll-runs", {"year": YEAR, "month": 6}, 201)
    url = f"/hr/payroll-runs/{run['id']}/payslips/{run['payslips'][0]['id']}/pdf"

    def text():
        r = api.get(url)
        assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
        return PdfReader(io.BytesIO(r.content)).pages[0].extract_text()

    draft = text()
    assert "Ana Paula" in draft and "Junho de" in draft and "Segurança social" in draft and "RASCUNHO" in draft
    assert "117" in draft.split("Líquido a receber")[1]
    api.ok("post", f"/hr/payroll-runs/{run['id']}/approve")
    assert "RASCUNHO" not in text()
    assert api.get(f"/hr/payroll-runs/{run['id']}/payslips/nao-existe/pdf").status_code == 404
