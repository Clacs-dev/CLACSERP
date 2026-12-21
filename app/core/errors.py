"""Formato único de erro: {"error": {code, message, field, correlation_id}} (doc. mestre §14.1)."""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm.exc import StaleDataError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.context import get_correlation_id


class AppError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400, field: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.field = field


def error_response(status_code: int, code: str, message: str, field: str | None = None, **extra) -> JSONResponse:
    body = {"code": code, "message": message, "field": field, "correlation_id": get_correlation_id(), **extra}
    return JSONResponse(status_code=status_code, content={"error": body})


def _is_contention(exc: OperationalError) -> bool:
    """Bloqueio por outro pedido: SQLite ocupado; PostgreSQL deadlock, serialização ou lock_timeout."""
    sqlstate = getattr(exc.orig, "sqlstate", None)
    return sqlstate in ("40001", "40P01", "55P03") or "database is locked" in str(exc.orig)


def _conflict_response() -> JSONResponse:
    return error_response(409, "concurrency.conflict",
                          "Outra operação alterou estes dados ao mesmo tempo. Nada foi gravado: tente novamente.")


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(StaleDataError)
    async def _stale(_: Request, exc: StaleDataError):
        return _conflict_response()

    @app.exception_handler(OperationalError)
    async def _operational(_: Request, exc: OperationalError):
        if not _is_contention(exc):
            raise exc
        return _conflict_response()

    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError):
        return error_response(exc.status_code, exc.code, exc.message, exc.field)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        errors = exc.errors()
        first = errors[0] if errors else {}
        loc = [str(p) for p in first.get("loc", []) if p not in ("body", "query", "path", "header")]
        details = [{"field": ".".join(str(p) for p in e.get("loc", [])[1:]), "message": e.get("msg")} for e in errors]
        return error_response(
            422, "validation_error", first.get("msg", "Dados inválidos."), ".".join(loc) or None, details=details
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException):
        response = error_response(exc.status_code, f"http_{exc.status_code}", str(exc.detail))
        if exc.headers:
            response.headers.update(exc.headers)
        return response

    @app.exception_handler(IntegrityError)
    async def _integrity(_: Request, exc: IntegrityError):
        return error_response(409, "conflict", "Registo duplicado ou em conflito com dados existentes.")
