"""Middleware de idempotência para operações POST (doc. mestre §13.3, §14.1).

Um POST com o cabeçalho `Idempotency-Key` é executado uma só vez: a resposta é guardada e, se o mesmo
pedido se repetir com a mesma chave, devolve-se a resposta guardada (com `X-Idempotent-Replay: true`),
sem reexecutar a operação. A chave é isolada por utilizador e empresa: ninguém recebe a resposta
de outra pessoa. Sem sessão válida, o cabeçalho é ignorado. Aplica-se apenas a respostas JSON com sucesso.

A chave é reservada antes de executar: um segundo pedido que chegue enquanto o primeiro corre (duplo
clique) recebe 409 `idempotency.in_progress` em vez de repetir a operação.
"""

import hashlib
import json
from datetime import timedelta, timezone

import jwt
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.database import SessionLocal, get_db
from app.core.errors import error_response
from app.core.security import decode_access_token
from app.models import IdempotencyKey
from app.models.base import utcnow

IN_PROGRESS = 0  # status_code de uma chave reservada, ainda sem resposta
ABANDONED_AFTER = timedelta(minutes=5)


def _open_session(request: Request):
    """Usa a base de dados do pedido (respeita o override dos testes); senão a sessão normal."""
    override = request.app.dependency_overrides.get(get_db)
    if override is not None:
        gen = override()
        return next(gen), gen
    return SessionLocal(), None


def _close(db, gen):
    if gen is not None:
        gen.close()
    else:
        db.close()


def _reserve(db, full_key: str, path: str) -> tuple[str | None, IdempotencyKey | None]:
    """Reserva a chave antes de executar. Devolve (id da reserva, None) ou (None, registo existente)."""
    rec = db.scalar(select(IdempotencyKey).where(IdempotencyKey.key == full_key))
    if rec is not None and rec.status_code == IN_PROGRESS:
        created = rec.created_at if rec.created_at.tzinfo else rec.created_at.replace(tzinfo=timezone.utc)
        if utcnow() - created > ABANDONED_AFTER:  # o servidor parou a meio: liberta a chave
            db.execute(delete(IdempotencyKey).where(IdempotencyKey.id == rec.id))
            rec = None
    if rec is not None:
        return None, rec
    mine = IdempotencyKey(key=full_key, method="POST", path=path[:300], status_code=IN_PROGRESS)
    db.add(mine)
    try:
        db.commit()
    except IntegrityError:  # outro pedido reservou-a neste instante
        db.rollback()
        return None, db.scalar(select(IdempotencyKey).where(IdempotencyKey.key == full_key))
    return mine.id, None


def _finish(request: Request, key_id: str, status_code: int | None = None, body: str | None = None) -> None:
    """Guarda a resposta com sucesso ou, sem ela, liberta a chave para se poder tentar de novo."""
    db, gen = _open_session(request)
    try:
        if status_code is None:
            db.execute(delete(IdempotencyKey).where(IdempotencyKey.id == key_id))
        else:
            db.execute(update(IdempotencyKey).where(IdempotencyKey.id == key_id)
                       .values(status_code=status_code, response_body=body))
        db.commit()
    finally:
        _close(db, gen)


def _user_id(request: Request) -> str | None:
    """Utilizador do token de acesso. O id, e não o token, para a repetição valer depois de o renovar."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    try:
        claims = decode_access_token(token.strip())
    except jwt.PyJWTError:
        return None
    return claims.get("sub") if claims.get("typ") == "access" else None


async def idempotency_middleware(request: Request, call_next):
    key = request.headers.get("Idempotency-Key")
    # As respostas de autenticação trazem tokens e códigos de recuperação: nunca se guardam.
    replayable = request.method == "POST" and not request.url.path.startswith("/api/v1/auth/")
    user_id = _user_id(request) if replayable and key else None
    if user_id is None:
        return await call_next(request)
    company = request.headers.get("X-Company-Id") or "-"
    full_key = hashlib.sha256(f"{company}\n{user_id}\n{key}".encode()).hexdigest()

    db, gen = _open_session(request)
    try:
        key_id, rec = _reserve(db, full_key, str(request.url.path))
    finally:
        _close(db, gen)
    if key_id is None:
        if rec is None or rec.status_code == IN_PROGRESS:
            return error_response(409, "idempotency.in_progress",
                                  "Um pedido com esta chave ainda está a ser processado. Aguarde e tente novamente.")
        if rec.path != str(request.url.path)[:300]:
            return error_response(422, "idempotency.key_reused", "Esta chave já foi usada noutra operação.")
        resp = JSONResponse(status_code=rec.status_code, content=json.loads(rec.response_body) if rec.response_body else None)
        resp.headers["X-Idempotent-Replay"] = "true"
        return resp

    try:
        response = await call_next(request)
        body = b""
        async for chunk in response.body_iterator:
            body += chunk
    except BaseException:
        _finish(request, key_id)
        raise

    if response.status_code < 400 and response.headers.get("content-type", "").startswith("application/json"):
        _finish(request, key_id, response.status_code, body.decode("utf-8"))
    else:
        _finish(request, key_id)

    return Response(content=body, status_code=response.status_code, headers=dict(response.headers),
                    media_type=response.media_type)
