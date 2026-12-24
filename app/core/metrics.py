"""Contadores deste processo: pedidos, erros e tempos. Recomeçam do zero quando o serviço reinicia."""

import logging
import time
from collections import Counter
from datetime import datetime, timezone
from threading import Lock

from starlette.requests import Request

from app.core.context import get_correlation_id

logger = logging.getLogger("clacs.requests")

SLOW_SECONDS = 5
started_at = time.time()
_lock = Lock()
requests: Counter = Counter()  # (método, rota, estado)
seconds: Counter = Counter()  # (método, rota)


def errors() -> int:
    with _lock:
        return sum(n for (_, _, status), n in requests.items() if status >= 500)


def snapshot() -> tuple[dict, dict]:
    with _lock:
        return dict(requests), dict(seconds)


async def metrics_middleware(request: Request, call_next):
    start, status = time.perf_counter(), 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        took = time.perf_counter() - start
        # A rota (/items/{id}) e não o endereço: senão havia um contador por registo.
        route = getattr(request.scope.get("route"), "path", "desconhecida")
        with _lock:
            requests[request.method, route, status] += 1
            seconds[request.method, route] += took
        if status >= 500 or took > SLOW_SECONDS:
            logger.warning("%s %s -> %s em %.2f s (correlation_id=%s)", request.method, route, status, took, get_correlation_id())


def started_at_iso() -> str:
    return datetime.fromtimestamp(started_at, timezone.utc).isoformat()
