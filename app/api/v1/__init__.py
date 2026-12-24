from fastapi import APIRouter

from app.api.v1 import (
    accounting, accounts, alerts, archive, audit, auth, bi, companies, exchange, hr, hr_people, imports, inventory,
    masterdata, public, purchasing, reports, roles, sales, series, system, treasury, two_factor, users,
)

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(auth.router)
api_router.include_router(two_factor.router)
api_router.include_router(companies.router)
api_router.include_router(users.router)
api_router.include_router(roles.router)
api_router.include_router(series.router)
api_router.include_router(masterdata.router)
api_router.include_router(sales.router)
api_router.include_router(inventory.router)
api_router.include_router(imports.router)
api_router.include_router(purchasing.router)
api_router.include_router(accounts.router)
api_router.include_router(exchange.router)
api_router.include_router(treasury.router)
api_router.include_router(accounting.router)
api_router.include_router(hr.router)
api_router.include_router(hr_people.router)
api_router.include_router(bi.router)
api_router.include_router(reports.router)
api_router.include_router(alerts.router)
api_router.include_router(archive.router)
api_router.include_router(public.router)
api_router.include_router(audit.router)
api_router.include_router(system.router)
