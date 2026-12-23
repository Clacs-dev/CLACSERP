"""Contratos, férias e ausências, assiduidade, avaliação e formação."""

from datetime import timedelta
from decimal import Decimal

from app.core.clock import today
from app.models import EmployeeContract
from tests.conftest import PASSWORD, login
from tests.test_hr import Api, api, staff  # noqa: F401

D = Decimal
# Março de 2025: começa num sábado, dia 3 é segunda-feira, tem 21 dias úteis.


def _day(n):
    return (today() + timedelta(days=n)).isoformat()


def refused(r, status, code):
    assert r.status_code == status and r.json()["error"]["code"] == code, r.text


def _contract(api, emp, **extra):  # noqa: F811
    return api.ok("post", "/hr/contracts", {"employee_id": emp["id"], "contract_type": "permanent", "start_date": "2024-01-01",
                                            "base_salary": "100000", **extra}, 201)


def _leave(api, emp, kind, first, last, approve=True, **extra):  # noqa: F811
    lv = api.ok("post", "/hr/leaves", {"employee_id": emp["id"], "kind": kind, "start_date": first, "end_date": last, **extra}, 201)
    return api.ok("post", f"/hr/leaves/{lv['id']}/decision", {"decision": "approved"}) if approve else lv


def _run(api, month, year=2025):  # noqa: F811
    return api.ok("post", "/hr/payroll-runs", {"year": year, "month": month}, 201)


# ---------- contratos ----------
def test_contract_rules(api, staff):  # noqa: F811
    emp = staff["emp"]
    base = {"employee_id": emp["id"], "contract_type": "fixed_term", "start_date": "2024-01-01", "base_salary": "1"}
    refused(api.post("/hr/contracts", base), 422, "hr.contract_end_required")
    refused(api.post("/hr/contracts", {**base, "end_date": "2023-12-31"}), 422, "hr.contract_dates")
    refused(api.post("/hr/contracts", {**base, "contract_type": "permanent", "end_date": "2025-01-01"}), 422, "hr.contract_permanent")
    refused(api.post("/hr/contracts", {**base, "end_date": "2024-06-30", "trial_end_date": "2024-07-01"}), 422, "hr.contract_trial")
    _contract(api, emp)
    refused(api.post("/hr/contracts", {**base, "end_date": "2024-06-30"}), 409, "hr.contract_overlap")


def test_raise_keeps_history_and_feeds_payroll(api, staff):  # noqa: F811
    emp = staff["emp"]
    first = _contract(api, emp)
    refused(api.post(f"/hr/contracts/{first['id']}/renew", {"base_salary": "1"}), 422, "hr.contract_start")
    second = api.ok("post", f"/hr/contracts/{first['id']}/renew", {"start_date": "2025-04-01", "base_salary": "150000"}, 201)
    assert second["previous_id"] == first["id"] and second["status"] == "active"
    states = {c["id"]: (c["status"], c["ended_on"]) for c in api.ok("get", f"/hr/contracts?employee_id={emp['id']}")["items"]}
    assert states[first["id"]] == ("ended", "2025-03-31")
    refused(api.post(f"/hr/contracts/{first['id']}/renew", {"start_date": "2025-06-01"}), 409, "hr.contract_state")

    card = api.ok("get", f"/hr/employees/{emp['id']}")
    assert D(card["base_salary"]) == 150000
    body = {"code": "E001", "full_name": "Ana P.", "base_salary": "150000"}
    r = api.c.patch(f"/api/v1/hr/employees/{emp['id']}", json=body, headers=api.h)
    assert r.status_code == 200, r.text
    r = api.c.patch(f"/api/v1/hr/employees/{emp['id']}", json={**body, "base_salary": "1"}, headers=api.h)
    refused(r, 409, "hr.salary_by_contract")
    # cada mês usa o contrato que valia então
    assert [D(_run(api, m)["payslips"][0]["base_salary"]) for m in (3, 4)] == [100000, 150000]


def test_ended_contract_leaves_payroll_but_expired_one_stays(api, staff):  # noqa: F811
    other = api.ok("post", "/hr/employees", {"code": "E002", "full_name": "Rui", "base_salary": "0"}, 201)
    c = _contract(api, staff["emp"])
    _contract(api, other, contract_type="fixed_term", end_date="2025-01-31", base_salary="50")
    refused(api.post(f"/hr/contracts/{c['id']}/end", {"ended_on": "2023-01-01", "reason": "Saída"}), 422, "hr.contract_dates")
    api.ok("post", f"/hr/contracts/{c['id']}/end", {"ended_on": "2025-03-15", "reason": "Saída"})
    assert len(_run(api, 3)["payslips"]) == 2  # mês de saída ainda conta
    april = _run(api, 4)["payslips"]
    assert len(april) == 1 and D(april[0]["base_salary"]) == 50


def test_expiring_contracts(api, staff):  # noqa: F811
    emp = staff["emp"]
    c = _contract(api, emp, contract_type="fixed_term", end_date=_day(20))
    assert api.ok("get", "/hr/contracts?expiring_in_days=10")["total"] == 0
    found = api.ok("get", "/hr/contracts?expiring_in_days=30")["items"]
    assert [(x["id"], x["days_to_end"]) for x in found] == [(c["id"], 20)]
    new = api.ok("post", f"/hr/contracts/{c['id']}/renew", {"end_date": _day(200), "base_salary": "120000"}, 201)
    assert new["start_date"] == _day(21) and new["status"] == "scheduled"
    assert api.ok("get", "/hr/contracts?expiring_in_days=30")["total"] == 0  # já tem continuação
    assert D(api.ok("get", f"/hr/employees/{emp['id']}")["base_salary"]) == 100000  # o novo ainda não começou


def test_scheduled_contract_reaches_the_employee_card(api, staff, session_factory):  # noqa: F811
    new = _contract(api, staff["emp"], start_date=_day(5), base_salary="7")
    with session_factory() as db:
        db.get(EmployeeContract, new["id"]).start_date = today()
        db.commit()
    _run(api, today().month, today().year)
    assert D(api.ok("get", f"/hr/employees/{staff['emp']['id']}")["base_salary"]) == 7


# ---------- férias e ausências ----------
def test_vacation_counts_working_days_and_balance(api, staff):  # noqa: F811
    emp = staff["emp"]
    url = f"/hr/employees/{emp['id']}/vacation-balance"
    h = api.ok("post", "/hr/holidays", {"day": "2025-03-04", "name": "Carnaval"}, 201)
    refused(api.post("/hr/holidays", {"day": "2025-03-04", "name": "Outro"}), 409, "hr.holiday_exists")
    lv = _leave(api, emp, "vacation", "2025-03-01", "2025-03-09", approve=False)
    assert lv["days"] == 4 and lv["paid"]  # 5 úteis menos o feriado
    b = api.ok("get", f"{url}?year=2025")
    assert (b["entitled"], b["pending"], b["available"]) == (22, 4, 18)
    refused(api.post("/hr/leaves", {"employee_id": emp["id"], "kind": "sick", "start_date": "2025-03-07",
                                    "end_date": "2025-03-12"}), 409, "hr.leave_overlap")
    refused(api.post("/hr/leaves", {"employee_id": emp["id"], "kind": "sick", "start_date": "2025-03-15",
                                    "end_date": "2025-03-16"}), 422, "hr.leave_no_days")
    refused(api.post("/hr/leaves", {"employee_id": emp["id"], "kind": "vacation", "start_date": "2025-12-30",
                                    "end_date": "2026-01-02"}), 422, "hr.vacation_year")
    assert api.ok("put", f"{url}/2025", {"days": 6})["available"] == 2
    big = {"employee_id": emp["id"], "kind": "vacation", "start_date": "2025-03-10", "end_date": "2025-03-12"}
    refused(api.post("/hr/leaves", big), 409, "hr.vacation_balance")
    api.ok("post", f"/hr/leaves/{lv['id']}/decision", {"decision": "rejected", "reason": "Serviço"})
    refused(api.post(f"/hr/leaves/{lv['id']}/decision", {"decision": "approved"}), 409, "hr.leave_state")
    api.ok("post", "/hr/leaves", big, 201)
    assert api.c.delete(f"/api/v1/hr/holidays/{h['id']}", headers=api.h).status_code == 204
    assert api.ok("get", "/hr/holidays?year=2025") == []


def test_unpaid_leave_reduces_the_payslip(api, staff):  # noqa: F811
    emp = staff["emp"]
    _leave(api, emp, "unjustified", "2025-02-27", "2025-03-05")  # 3 dias em Março
    _leave(api, emp, "sick", "2025-03-10", "2025-03-11")         # paga: não desconta
    _leave(api, emp, "unpaid", "2025-03-20", "2025-03-20", approve=False)
    run = _run(api, 3)
    slip = run["payslips"][0]
    lines = {ln["code"]: D(ln["amount"]) for ln in slip["lines"]}
    assert lines["FALTAS"] == D("14285.71") and lines["INSS"] == D("2571.43")  # 3/21 do base; 3% do resto
    assert D(slip["net"]) == 120000 - D("14285.71") - D("2571.43")

    pending = api.ok("get", "/hr/leaves?status=pending")["items"][0]
    api.ok("post", f"/hr/leaves/{pending['id']}/decision", {"decision": "approved"})
    redone = api.ok("post", f"/hr/payroll-runs/{run['id']}/recalculate")
    assert len(redone["payslips"]) == 1 and {ln["code"]: D(ln["amount"]) for ln in redone["payslips"][0]["lines"]}["FALTAS"] == D("19047.62")
    api.ok("post", f"/hr/payroll-runs/{run['id']}/approve")
    refused(api.post(f"/hr/payroll-runs/{run['id']}/recalculate"), 409, "hr.run_state")
    refused(api.post(f"/hr/leaves/{pending['id']}/cancel", {}), 409, "hr.payroll_done")
    late = _leave(api, emp, "unpaid", "2025-03-25", "2025-03-25", approve=False)
    refused(api.post(f"/hr/leaves/{late['id']}/decision", {"decision": "approved"}), 409, "hr.payroll_done")
    api.ok("post", f"/hr/payroll-runs/{run['id']}/cancel", {"reason": "Falta por lançar"})
    api.ok("post", f"/hr/leaves/{late['id']}/decision", {"decision": "approved"})
    assert api.ok("post", f"/hr/payroll-runs/{run['id']}/recalculate")["status"] == "draft"


def test_month_fully_unpaid_never_goes_negative(api, staff):  # noqa: F811
    _leave(api, staff["emp"], "unpaid", "2025-03-01", "2025-03-31")
    slip = _run(api, 3)["payslips"][0]
    assert D(slip["net"]) == 20000  # só o subsídio fixo


# ---------- assiduidade ----------
def test_attendance_and_monthly_summary(api, staff):  # noqa: F811
    emp = staff["emp"]

    def put(*rows):
        return api.put("/hr/attendance", {"records": [
            {"employee_id": emp["id"], "day": d, "check_in": i, "check_out": o, "break_minutes": b} for d, i, o, b in rows]})

    _leave(api, emp, "sick", "2025-03-05", "2025-03-06")
    r = put(("2025-03-03", "08:00", "18:30", 60), ("2025-03-04", "22:00", "06:00", 0), ("2025-03-08", "09:00", "11:00", 0))
    assert r.status_code == 200 and [x["worked_minutes"] for x in r.json()] == [570, 480, 120]
    refused(put(("2025-03-05", "08:00", "17:00", 0)), 409, "hr.attendance_on_leave")
    refused(put((_day(1), "08:00", "17:00", 0)), 422, "hr.attendance_future")
    refused(put(("2025-03-07", "08:00", "08:00", 0)), 422, "hr.attendance_times")
    refused(put(("2025-03-07", "08:00", "09:00", 60)), 422, "hr.attendance_times")
    refused(put(("2025-03-07", "08:00", "17:00", 0), ("2025-03-07", "08:00", "17:00", 0)), 422, "hr.attendance_repeated")
    clash = _leave(api, emp, "sick", "2025-03-04", "2025-03-04", approve=False)
    refused(api.post(f"/hr/leaves/{clash['id']}/decision", {"decision": "approved"}), 409, "hr.leave_worked")

    s = api.ok("get", "/hr/attendance/summary?year=2025&month=3")[0]
    assert (s["work_days"], s["days_present"], s["leave_days"]) == (21, 3, {"sick": 2})
    assert len(s["unexplained_days"]) == 17 and s["unexplained_days"][0] == "2025-03-07"
    assert D(s["worked_hours"]) == D("19.5") and D(s["overtime_hours"]) == D("3.5")  # 1,5 de segunda + 2 de sábado

    put(("2025-03-03", "08:00", "17:00", 60))  # corrigir não duplica
    rows = api.ok("get", f"/hr/attendance?employee_id={emp['id']}&date_to=2025-03-03")
    assert rows["total"] == 1 and rows["items"][0]["worked_minutes"] == 480
    assert api.c.delete(f"/api/v1/hr/attendance/{rows['items'][0]['id']}", headers=api.h).status_code == 204
    assert api.ok("get", "/hr/attendance")["total"] == 2


# ---------- avaliação e formação ----------
def test_appraisal_weighted_score_and_lock(api, staff):  # noqa: F811
    body = {"employee_id": staff["emp"]["id"], "period_start": "2025-01-01", "period_end": "2025-06-30", "reviewer": "Rui",
            "lines": [{"criterion": "Qualidade", "weight": "2", "score": "90"}, {"criterion": "Prazos", "score": "70"}]}
    a = api.ok("post", "/hr/appraisals", body, 201)
    assert D(a["score"]) == D("83.33")
    assert api.post("/hr/appraisals", {**body, "period_end": "2024-01-01"}).status_code == 422
    a = api.ok("put", f"/hr/appraisals/{a['id']}", {**body, "lines": body["lines"][1:]})
    assert D(a["score"]) == 70 and len(a["lines"]) == 1
    assert api.ok("post", f"/hr/appraisals/{a['id']}/close")["status"] == "closed"
    refused(api.put(f"/hr/appraisals/{a['id']}", body), 409, "hr.appraisal_state")


def test_training_and_expiring_certificates(api, staff):  # noqa: F811
    eid = staff["emp"]["id"]
    body = {"title": "Primeiros socorros", "start_date": "2025-03-03", "end_date": "2025-03-04", "hours": "12"}

    def done(valid):
        t = api.ok("post", "/hr/trainings", body, 201)
        api.ok("put", f"/hr/trainings/{t['id']}/participants", {"participants": [{"employee_id": eid}]})
        t = api.ok("put", f"/hr/trainings/{t['id']}/participants", {"participants": [
            {"employee_id": eid, "status": "completed", "score": "80", "certificate": "C-1", "valid_until": valid}]})
        assert len(t["participants"]) == 1
        return api.ok("post", f"/hr/trainings/{t['id']}/complete")

    first = done(_day(10))
    refused(api.put(f"/hr/trainings/{first['id']}", body), 409, "hr.training_state")
    assert [c["days_to_end"] for c in api.ok("get", "/hr/certificates")] == [10]
    done(_day(700))
    assert api.ok("get", "/hr/certificates") == []  # renovado
    assert api.ok("get", f"/hr/trainings?employee_id={eid}")["total"] == 2

    future = api.ok("post", "/hr/trainings", {**body, "start_date": _day(1), "end_date": _day(2)}, 201)
    twice = {"participants": [{"employee_id": eid}, {"employee_id": eid}]}
    refused(api.put(f"/hr/trainings/{future['id']}/participants", twice), 422, "hr.training_repeated")
    refused(api.post(f"/hr/trainings/{future['id']}/complete"), 409, "hr.training_not_over")
    assert api.ok("post", f"/hr/trainings/{future['id']}/cancel", {"reason": "Adiada"})["status"] == "cancelled"


def test_permissions_and_company_isolation(client, api, staff, org_b):  # noqa: F811
    roles = {r["code"]: r["id"] for r in api.ok("get", "/roles")}
    for code, expected in (("hr", 201), ("finance", 403)):
        user = api.ok("post", "/users", {"email": f"{code}@example.com", "full_name": code, "password": PASSWORD}, 201)
        api.ok("post", f"/users/{user['id']}/assignments", {"company_id": api.h["X-Company-Id"], "role_id": roles[code]}, 201)
        who = Api(client, {**login(client, f"{code}@example.com"), "X-Company-Id": api.h["X-Company-Id"]})
        day = "2025-03-03" if code == "hr" else "2025-03-10"
        r = who.post("/hr/leaves", {"employee_id": staff["emp"]["id"], "kind": "sick", "start_date": day, "end_date": day})
        assert r.status_code == expected, r.text
    other = Api(client, {**login(client, org_b["admin_email"]), "X-Company-Id": org_b["company_id"]})
    assert other.get(f"/hr/employees/{staff['emp']['id']}/vacation-balance").status_code == 404
    assert other.ok("get", "/hr/leaves")["total"] == 0
