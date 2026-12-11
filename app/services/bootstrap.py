"""Criação idempotente do catálogo de permissões, perfis de sistema e da primeira organização."""

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from datetime import date

from app.core.catalog import (
    DEFAULT_ACCOUNT_MAPPING,
    DEFAULT_ACCOUNTS,
    DEFAULT_CURRENCIES,
    DEFAULT_JOURNALS,
    DEFAULT_TAX_CODES,
    DEFAULT_UNITS,
    PERMISSIONS,
    SYSTEM_ROLES,
)
from app.core.security import hash_password
from app.models import (
    Account,
    AccountMapping,
    Company,
    Currency,
    Journal,
    Permission,
    Role,
    TaxCode,
    Tenant,
    Unit,
    User,
    UserCompanyRole,
    Warehouse,
)
from app.services import audit


def sync_permissions(db: Session) -> None:
    existing = {p.code: p for p in db.scalars(select(Permission))}
    for code, (module, description) in PERMISSIONS.items():
        perm = existing.get(code)
        if perm is None:
            db.add(Permission(code=code, module=module, description=description))
        else:
            perm.module, perm.description = module, description
    db.flush()


def ensure_system_roles(db: Session, tenant_id: str) -> dict[str, Role]:
    perms = {p.code: p for p in db.scalars(select(Permission))}
    roles = {r.code: r for r in db.scalars(select(Role).where(Role.tenant_id == tenant_id))}
    for code, (name, perm_codes) in SYSTEM_ROLES.items():
        role = roles.get(code)
        if role is None:
            role = Role(tenant_id=tenant_id, code=code, name=name, is_system=True)
            db.add(role)
            roles[code] = role
        role.permissions = [perms[c] for c in perm_codes]
    db.flush()
    return roles


def sync_system_roles(db: Session) -> None:
    """Re-sincroniza os perfis de sistema de TODAS as organizações com o catálogo.

    Corrige a deriva de privilégios: quando se acrescentam permissões ao código, os perfis
    de sistema (`company_admin`, `auditor`, …) das organizações já existentes passam a incluí-las.
    Deve correr no arranque, depois de `sync_permissions`.
    """
    for tenant_id in list(db.scalars(select(Tenant.id))):
        ensure_system_roles(db, tenant_id)
    db.flush()


def ensure_company_defaults(db: Session, company: Company) -> None:
    """Impostos, unidades, moedas e armazéns por defeito de uma empresa (idempotente)."""
    # Moedas: as do catálogo + a moeda base da empresa (garantida, com 2 casas por omissão).
    existing_cur = set(db.scalars(select(Currency.code).where(Currency.company_id == company.id)))
    wanted = {c[0]: c for c in DEFAULT_CURRENCIES}
    base = (company.base_currency or "AOA").strip().upper()
    wanted.setdefault(base, (base, base, None, 2))
    for code, name, symbol, decimal_places in wanted.values():
        if code not in existing_cur:
            db.add(Currency(tenant_id=company.tenant_id, company_id=company.id, code=code,
                            name=name, symbol=symbol, decimal_places=decimal_places))

    taxes = set(db.scalars(select(TaxCode.code).where(TaxCode.company_id == company.id)))
    for code, name, rate, exemption_code, exemption_reason in DEFAULT_TAX_CODES:
        if code not in taxes:
            db.add(
                TaxCode(
                    tenant_id=company.tenant_id, company_id=company.id, code=code, name=name, rate=Decimal(rate),
                    exemption_code=exemption_code, exemption_reason=exemption_reason,
                )
            )
    units = set(db.scalars(select(Unit.code).where(Unit.company_id == company.id)))
    for code, name, decimals in DEFAULT_UNITS:
        if code not in units:
            db.add(Unit(tenant_id=company.tenant_id, company_id=company.id, code=code, name=name, decimals=decimals))
    # Armazéns por defeito: principal (stock) e trânsito (transferências) — Fase 2.
    warehouses = set(db.scalars(select(Warehouse.code).where(Warehouse.company_id == company.id)))
    if "PRINCIPAL" not in warehouses:
        db.add(Warehouse(tenant_id=company.tenant_id, company_id=company.id, code="PRINCIPAL",
                         name="Armazém principal", is_default=True))
    if "TRANSITO" not in warehouses:
        db.add(Warehouse(tenant_id=company.tenant_id, company_id=company.id, code="TRANSITO",
                         name="Trânsito", is_transit=True))
    db.flush()
    ensure_accounting_defaults(db, company)


def ensure_accounting_defaults(db: Session, company: Company) -> None:
    """Plano de contas, diários, período do ano e mapeamento por defeito (Fase 6, idempotente).
    SIMPLIFICADO — a validar por contabilista habilitado em Angola (§9)."""
    accounts = {a.code: a for a in db.scalars(select(Account).where(Account.company_id == company.id))}
    for code, name, nature, postable in DEFAULT_ACCOUNTS:
        if code not in accounts:
            acc = Account(tenant_id=company.tenant_id, company_id=company.id, code=code, name=name,
                          nature=nature, is_postable=postable)
            db.add(acc)
            accounts[code] = acc
    journals = {j.code: j for j in db.scalars(select(Journal).where(Journal.company_id == company.id))}
    for code, name, jtype in DEFAULT_JOURNALS:
        if code not in journals:
            j = Journal(tenant_id=company.tenant_id, company_id=company.id, code=code, name=name, journal_type=jtype)
            db.add(j)
            journals[code] = j
    # Exercício concreto do ano corrente (com os 12 períodos mensais), em vez de um período anual solto.
    from app.services.fiscalyear import seed_fiscal_year
    seed_fiscal_year(db, company)
    db.flush()
    if not db.scalar(select(AccountMapping.id).where(AccountMapping.company_id == company.id)):
        db.add(AccountMapping(
            tenant_id=company.tenant_id, company_id=company.id,
            customers_account_id=accounts[DEFAULT_ACCOUNT_MAPPING["customers"]].id,
            suppliers_account_id=accounts[DEFAULT_ACCOUNT_MAPPING["suppliers"]].id,
            sales_account_id=accounts[DEFAULT_ACCOUNT_MAPPING["sales"]].id,
            purchases_account_id=accounts[DEFAULT_ACCOUNT_MAPPING["purchases"]].id,
            vat_payable_account_id=accounts[DEFAULT_ACCOUNT_MAPPING["vat_payable"]].id,
            vat_recoverable_account_id=accounts[DEFAULT_ACCOUNT_MAPPING["vat_recoverable"]].id,
            cash_account_id=accounts["11"].id, bank_account_id=accounts["12"].id,
            sales_journal_id=journals["VD"].id, purchases_journal_id=journals["CP"].id,
            treasury_journal_id=journals["TZ"].id,
        ))
    db.flush()


@dataclass
class BootstrapInput:
    tenant_code: str
    tenant_name: str
    company_code: str
    company_name: str
    admin_email: str
    admin_password: str
    admin_name: str = "Administrador"
    company_nif: str | None = None


def bootstrap_tenant(db: Session, data: BootstrapInput) -> tuple[Tenant, Company, User]:
    """Cria organização, empresa, perfis e administrador. Devolve os existentes se já houver."""
    sync_permissions(db)
    tenant = db.scalar(select(Tenant).where(Tenant.code == data.tenant_code))
    if tenant is not None:
        company = db.scalar(select(Company).where(Company.tenant_id == tenant.id).order_by(Company.created_at))
        admin = db.scalar(select(User).where(User.tenant_id == tenant.id, User.is_tenant_admin.is_(True)))
        ensure_system_roles(db, tenant.id)
        return tenant, company, admin

    tenant = Tenant(code=data.tenant_code, name=data.tenant_name)
    db.add(tenant)
    db.flush()
    company = Company(
        tenant_id=tenant.id, code=data.company_code, legal_name=data.company_name, nif=data.company_nif or None
    )
    admin = User(
        tenant_id=tenant.id,
        email=data.admin_email.lower(),
        full_name=data.admin_name,
        password_hash=hash_password(data.admin_password),
        is_tenant_admin=True,
    )
    db.add_all([company, admin])
    db.flush()
    roles = ensure_system_roles(db, tenant.id)
    ensure_company_defaults(db, company)
    db.add(UserCompanyRole(user_id=admin.id, company_id=company.id, role_id=roles["company_admin"].id))
    audit.record(db, action="bootstrap", entity="tenant", entity_id=tenant.id, tenant_id=tenant.id)
    db.flush()
    return tenant, company, admin


def ensure_bootstrap(db: Session) -> bool:
    """Cria a 1ª organização/empresa/administrador a partir das variáveis BOOTSTRAP_* se ainda não existir.

    Idempotente e silenciosa: se a organização já existir, ou se faltarem as credenciais de admin,
    não faz nada. Pensada para correr no arranque (ex.: Render), além do `scripts/seed.py`.
    Devolve True se criou a organização.
    """
    import os

    tenant_code = os.getenv("BOOTSTRAP_TENANT_CODE", "CLACS")
    if db.scalar(select(Tenant.id).where(Tenant.code == tenant_code)):
        return False
    email = os.getenv("BOOTSTRAP_ADMIN_EMAIL")
    password = os.getenv("BOOTSTRAP_ADMIN_PASSWORD")
    if not email or not password or len(password) < 8:
        return False  # sem credenciais válidas: não cria (não bloqueia o arranque)
    bootstrap_tenant(
        db,
        BootstrapInput(
            tenant_code=tenant_code,
            tenant_name=os.getenv("BOOTSTRAP_TENANT_NAME", "CLACS Tecnologia"),
            company_code=os.getenv("BOOTSTRAP_COMPANY_CODE", "CLACS"),
            company_name=os.getenv("BOOTSTRAP_COMPANY_NAME", "CLACS Tecnologia, Lda"),
            company_nif=os.getenv("BOOTSTRAP_COMPANY_NIF"),
            admin_email=email,
            admin_password=password,
            admin_name=os.getenv("BOOTSTRAP_ADMIN_NAME", "Administrador"),
        ),
    )
    return True
