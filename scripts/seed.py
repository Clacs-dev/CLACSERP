"""Cria a primeira organização, empresa e administrador a partir das variáveis BOOTSTRAP_*.

Idempotente: se a organização já existir, apenas sincroniza permissões e perfis de sistema.
Uso: python -m scripts.seed
"""

import os
import sys

from dotenv import load_dotenv
from sqlalchemy import select

from app.core.database import SessionLocal
from app.models import Company, Tenant
from app.services.bootstrap import BootstrapInput, bootstrap_tenant, ensure_company_defaults, ensure_system_roles, sync_permissions

load_dotenv()


def main() -> int:
    tenant_code = os.getenv("BOOTSTRAP_TENANT_CODE", "CLACS")
    with SessionLocal() as db:
        sync_permissions(db)
        tenant_id = db.scalar(select(Tenant.id).where(Tenant.code == tenant_code))
        if tenant_id:
            ensure_system_roles(db, tenant_id)
            for company in db.scalars(select(Company).where(Company.tenant_id == tenant_id)):
                ensure_company_defaults(db, company)
            db.commit()
            print(f"Organização {tenant_code} já existe: permissões, perfis e valores por defeito sincronizados.")
            return 0

        email = os.getenv("BOOTSTRAP_ADMIN_EMAIL")
        password = os.getenv("BOOTSTRAP_ADMIN_PASSWORD")
        if not email or not password or len(password) < 8:
            print("Defina BOOTSTRAP_ADMIN_EMAIL e BOOTSTRAP_ADMIN_PASSWORD (mín. 8 caracteres).", file=sys.stderr)
            return 1

        _, company, admin = bootstrap_tenant(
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
        db.commit()
        print(f"Criados: organização {tenant_code}, empresa {company.code}, administrador {admin.email}.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
