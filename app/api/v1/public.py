"""Validação pública de documentos (sem autenticação), por link com token.

Links gerados no arquivo digital. Respeita expiração, revogação e acesso restrito por email.
"""

from html import escape

from fastapi import APIRouter, Depends, Form, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.errors import AppError
from app.services import archive as svc

router = APIRouter(prefix="/public", tags=["Validação pública"])


def _html_page(title: str, body: str, ok: bool = True) -> str:
    color = "#0b7a3b" if ok else "#b02a37"
    return f"""<!doctype html><html lang="pt"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
 body{{font-family:system-ui,Segoe UI,Roboto,sans-serif;background:#f3f5f8;margin:0;padding:24px;color:#1f2933}}
 .card{{max-width:620px;margin:24px auto;background:#fff;border-radius:14px;box-shadow:0 6px 24px rgba(0,0,0,.08);overflow:hidden}}
 .top{{background:{color};color:#fff;padding:18px 22px;font-weight:700;font-size:18px}}
 .body{{padding:22px}}
 table{{width:100%;border-collapse:collapse;font-size:14px}}
 td{{padding:7px 4px;border-bottom:1px solid #eef2f6;vertical-align:top}}
 td.k{{color:#52606d;width:42%}}
 .badge{{display:inline-block;padding:4px 10px;border-radius:20px;font-size:12px;font-weight:700;color:#fff;background:{color}}}
 .btn{{display:inline-block;margin-top:16px;background:#0b5d8f;color:#fff;text-decoration:none;padding:10px 16px;border-radius:9px;font-weight:600}}
 input{{padding:10px;border:1px solid #c7d0d9;border-radius:9px;width:100%;box-sizing:border-box;margin-top:8px}}
 .muted{{color:#7b8794;font-size:12px;margin-top:14px}}
</style></head><body><div class="card"><div class="top">{title}</div><div class="body">{body}</div></div>
<p class="muted" style="text-align:center">CLACS ERP — Validação de documentos (DP 71/23)</p></body></html>"""


def _validation_body(p: dict, token: str) -> str:
    ok = p["integridade_ok"]
    badge = "✓ Documento íntegro" if ok else "✗ Integridade não confirmada"
    rows = [
        ("Emitente", f'{p["emitente"] or "—"} (NIF {p["emitente_nif"] or "—"})'),
        ("Documento", f'{p["tipo"]} {p["numero"]}'),
        ("Módulo", p["modulo"]),
        ("Data", p["data"]),
        ("Parceiro", f'{p["parceiro"] or "—"} (NIF {p["parceiro_nif"] or "—"})'),
        ("Total", f'{p["total"]} {p["moeda"]}'),
        ("Assinatura (hash)", p["assinatura"] or "—"),
        ("SHA-256", p["sha256"]),
    ]
    if p["estornado"]:
        badge = f"✗ Documento estornado em {p['data_estorno']}: já não tem efeito"
    tr = "".join(f'<tr><td class="k">{k}</td><td>{escape(str(v))}</td></tr>' for k, v in rows)
    return (f'<p><span class="badge">{badge}</span></p><table>{tr}</table>'
            f'<a class="btn" href="/api/v1/public/d/{token}/pdf">Abrir PDF</a>')


def _wall_body(token: str) -> str:
    return (
        '<p>Este documento tem acesso restrito. Introduza o seu email autorizado e enviar-lhe-emos o link pessoal.</p>'
        f'<form method="post" action="/api/v1/public/d/{token}/request-access">'
        '<input type="email" name="email" placeholder="o-seu-email@exemplo.ao" required>'
        '<button class="btn" type="submit" style="border:0">Receber link</button></form>'
    )


@router.get("/d/{token}", response_class=HTMLResponse, summary="Página pública de validação de um documento")
def view(token: str, db: Session = Depends(get_db)):
    try:
        state = svc.resolve_public(db, token)
    except AppError as e:
        return HTMLResponse(_html_page("Link indisponível", f"<p>{e.message}</p>", ok=False), status_code=e.status_code)
    if state["restricted_wall"]:
        return HTMLResponse(_html_page("Acesso restrito", _wall_body(token)))
    svc.register_view(db, state["share"], state["recipient"])
    db.commit()
    payload = svc.validation_payload(db, state["archive"])
    return HTMLResponse(_html_page("Validação de documento", _validation_body(payload, token), ok=not payload["estornado"]))


@router.get("/d/{token}/json", summary="Validação de um documento (JSON)")
def view_json(token: str, db: Session = Depends(get_db)):
    state = svc.resolve_public(db, token)
    if state["restricted_wall"]:
        raise AppError("archive.restricted", "Acesso restrito; peça o link pelo seu email.", 403)
    svc.register_view(db, state["share"], state["recipient"])
    db.commit()
    return svc.validation_payload(db, state["archive"])


@router.get("/d/{token}/pdf", summary="Descarregar o PDF validado")
def view_pdf(token: str, db: Session = Depends(get_db)):
    state = svc.resolve_public(db, token)
    if state["restricted_wall"]:
        raise AppError("archive.restricted", "Acesso restrito; peça o link pelo seu email.", 403)
    a = state["archive"]
    return Response(content=svc.get_pdf(a), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{a.filename}"'})


@router.post("/d/{token}/request-access", response_class=HTMLResponse, summary="Pedir o link pessoal (acesso restrito)")
def request_access(token: str, email: str = Form(...), db: Session = Depends(get_db)):
    svc.request_access(db, token, email)
    db.commit()
    return HTMLResponse(_html_page(
        "Pedido recebido",
        "<p>Se o email estiver autorizado, enviámos-lhe o link pessoal de validação.</p>"))
