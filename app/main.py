import secrets
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.v1 import api_router
from app.core.config import get_settings
from app.core.context import correlation_id_var
from app.core.database import SessionLocal, engine, get_db, upgrade_database
from app.core.errors import AppError, error_response, register_error_handlers
from app.core.idempotency import idempotency_middleware
from app.core.metrics import metrics_middleware
from app.services import monitoring, scheduler
from app.services.bootstrap import ensure_bootstrap, sync_permissions, sync_system_roles

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Garante o esquema (migrações) antes de tocar nas tabelas — o arranque no Render não as corre.
    upgrade_database()
    # O catálogo de permissões acompanha sempre o código; cria o admin inicial se ainda não existir.
    with SessionLocal() as db:
        sync_permissions(db)
        sync_system_roles(db)  # corrige a deriva de privilégios dos perfis de sistema já existentes
        ensure_bootstrap(db)
        db.commit()
    stop = scheduler.start(SessionLocal, engine) if settings.scheduler_enabled else None
    yield
    if stop is not None:
        stop.set()


app = FastAPI(
    title=settings.app_name,
    version="0.9.0",
    description=(
        "CLACS ERP — API. Organizações, empresas, utilizadores, permissões e auditoria; "
        "mestres, vendas, compras, inventário, contas correntes, tesouraria, contabilidade, RH e BI. "
        "Conformidade fiscal (AO): requisitos da factura e assinatura SAF-T, 2.ª via e menções de "
        "rectificação (DP 292/18); arquivo digital de documentos por ano/mês com integridade SHA-256, "
        "recibos por email e links públicos de validação (DP 71/23, art. 26.º/27.º)."
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Correlation-Id"],
)


# Antes do correlation_id na lista = por dentro dele: assim os registos já o trazem.
app.middleware("http")(metrics_middleware)


@app.middleware("http")
async def correlation_id_middleware(request: Request, call_next):
    cid = request.headers.get("X-Correlation-Id") or str(uuid.uuid4())
    token = correlation_id_var.set(cid[:64])
    try:
        response = await call_next(request)
    finally:
        correlation_id_var.reset(token)
    response.headers["X-Correlation-Id"] = cid[:64]
    return response


# Idempotência de operações POST (Idempotency-Key): não duplica movimentos em pedidos repetidos.
app.middleware("http")(idempotency_middleware)

register_error_handlers(app)
app.include_router(api_router)


@app.get("/health", tags=["Sistema"])
def health():
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
    except Exception:
        return error_response(503, "database_unavailable", "Base de dados indisponível.")
    return {"status": "ok", "version": app.version}


@app.get("/metrics", tags=["Sistema"], include_in_schema=False)
def metrics(request: Request, db: Session = Depends(get_db)):
    """Formato Prometheus. Exige `Authorization: Bearer <METRICS_TOKEN>`."""
    token, given = get_settings().metrics_token, request.headers.get("Authorization", "")
    if not token or not secrets.compare_digest(given.encode(), f"Bearer {token}".encode()):
        raise AppError("http_404", "Not Found", 404)
    return PlainTextResponse(monitoring.prometheus(db))
