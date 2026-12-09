"""Middleware de idempotência para operações POST (doc. mestre §13.3, §14.1).

Um POST com o cabeçalho `Idempotency-Key` é executado uma só vez: a resposta é guardada e, se o mesmo
pedido se repetir com a mesma chave, devolve-se a resposta guardada (com `X-Idempotent-Replay: true`),
sem reexecutar a operação. A chave é isolada por empresa (cabeçalho `X-Company-Id`). Aplica-se apenas a
respostas JSON com sucesso (status < 400).
"""

import json

from sqlalchemy import select
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.database import SessionLocal, get_db
from app.models import IdempotencyKey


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


async def idempotency_middleware(request: Request, call_next):
    key = request.headers.get("Idempotency-Key")
    if request.method != "POST" or not key:
        return await call_next(request)
    company = request.headers.get("X-Company-Id") or "-"
    full_key = f"{company}:{key}"[:200]

    db, gen = _open_session(request)
    try:
        rec = db.scalar(select(IdempotencyKey).where(IdempotencyKey.key == full_key))
    finally:
        _close(db, gen)
    if rec is not None:
        resp = JSONResponse(status_code=rec.status_code, content=json.loads(rec.response_body) if rec.response_body else None)
        resp.headers["X-Idempotent-Replay"] = "true"
        return resp

    response = await call_next(request)
    body = b""
    async for chunk in response.body_iterator:
        body += chunk

    if response.status_code < 400 and response.headers.get("content-type", "").startswith("application/json"):
        db, gen = _open_session(request)
        try:
            db.add(IdempotencyKey(key=full_key, method="POST", path=str(request.url.path)[:300],
                                  status_code=response.status_code, response_body=body.decode("utf-8")))
            db.commit()
        except Exception:
            db.rollback()  # chave já gravada por um pedido concorrente — mantém-se o primeiro resultado
        finally:
            _close(db, gen)

    return Response(content=body, status_code=response.status_code, headers=dict(response.headers),
                    media_type=response.media_type)
