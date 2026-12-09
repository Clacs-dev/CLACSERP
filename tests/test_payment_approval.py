from decimal import Decimal

import pytest

from tests.conftest import PASSWORD, login

D = Decimal


class Api:
    def __init__(self, client, headers):
        self.c, self.h = client, headers

    def get(self, u):
        return self.c.get(f"/api/v1{u}", headers=self.h)

    def post(self, u, j=None):
        return self.c.post(f"/api/v1{u}", json=j, headers=self.h)

    def patch(self, u, j=None):
        return self.c.patch(f"/api/v1{u}", json=j, headers=self.h)

    def ok(self, method, u, j=None, code=None):
        r = self.get(u) if method == "get" else getattr(self, method)(u, j)
        assert r.status_code in ((code,) if code else (200, 201)), r.text
        return r.json()


@pytest.fixture()
def admin(client, org_a):
    return Api(client, {**login(client, org_a["admin_email"]), "X-Company-Id": org_a["company_id"]})


@pytest.fixture()
def supplier(admin):
    return admin.ok("post", "/purchasing/suppliers", {"code": "F001", "legal_name": "Fornecedor"}, 201)


def test_small_payment_is_confirmed_without_approval(admin, supplier):
    admin.ok("patch", "/companies/current", {"payment_approval_limit": "50000"})
    s = admin.ok("post", "/accounts/payments", {"party_id": supplier["id"], "amount": "10000"}, 201)
    assert s["status"] == "confirmed" and s["doc_number"]


def test_receipt_never_needs_approval(admin, org_a):
    admin.ok("patch", "/companies/current", {"payment_approval_limit": "100"})
    cust = admin.ok("post", "/customers", {"code": "C001", "name": "Cliente"}, 201)
    s = admin.ok("post", "/accounts/receipts", {"party_id": cust["id"], "amount": "99999"}, 201)
    assert s["status"] == "confirmed"


def test_large_payment_needs_approval_and_segregation(client, admin, org_a, supplier):
    admin.ok("patch", "/companies/current", {"payment_approval_limit": "50000"})
    s = admin.ok("post", "/accounts/payments", {"party_id": supplier["id"], "amount": "120000"}, 201)
    assert s["status"] == "pending_approval" and s["doc_number"] is None   # ainda não numerado/executado

    # quem registou não pode aprovar
    r = admin.post(f"/accounts/payments/{s['id']}/approve")
    assert r.status_code == 409 and r.json()["error"]["code"] == "accounts.segregation", r.text

    # segundo utilizador (administrador) aprova
    admin.ok("post", "/users", {"email": "gestor@a.example.com", "full_name": "Gestor Financeiro",
                                "password": PASSWORD, "is_tenant_admin": True}, 201)
    approver = Api(client, {**login(client, "gestor@a.example.com"), "X-Company-Id": org_a["company_id"]})
    approved = approver.ok("post", f"/accounts/payments/{s['id']}/approve")
    assert approved["status"] == "confirmed" and approved["doc_number"]

    # reaprovar é idempotente
    again = approver.ok("post", f"/accounts/payments/{s['id']}/approve")
    assert again["status"] == "confirmed" and again["doc_number"] == approved["doc_number"]
