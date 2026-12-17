"""Arquivo digital de documentos fiscais: consulta, exportação e links de validação."""

from datetime import timedelta

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.models.archive import DocumentArchive, DocumentShare
from app.models.base import utcnow
from app.schemas.archive import ShareCreateIn
from app.services import archive as svc
from app.services.lookup import get_in_company

router = APIRouter(prefix="/archive", tags=["Arquivo digital"])

READ = require_permission("archive.read")
SHARE = require_permission("archive.share")


def _arch_out(a: DocumentArchive) -> dict:
    return {
        "id": a.id, "module": a.module, "kind": a.kind, "doc_type": a.doc_type, "doc_number": a.doc_number,
        "party_id": a.party_id, "party_name": a.party_name, "party_nif": a.party_nif,
        "issue_date": a.issue_date.isoformat(), "year": a.year, "month": a.month,
        "currency": a.currency, "total": str(a.total), "sha256": a.sha256, "size": a.size,
        "fiscal_hash": a.fiscal_hash, "filename": a.filename, "created_at": a.created_at.isoformat(),
    }


def _share_out(s: DocumentShare) -> dict:
    return {
        "id": s.id, "visibility": s.visibility, "token": s.token, "link": svc.public_link(s.token),
        "expires_at": s.expires_at.isoformat() if s.expires_at else None,
        "revoked_at": s.revoked_at.isoformat() if s.revoked_at else None,
        "view_count": s.view_count, "note": s.note, "created_at": s.created_at.isoformat(),
        "recipients": [
            {"email": r.email, "link": svc.public_link(r.token), "view_count": r.view_count,
             "sent_at": r.sent_at.isoformat() if r.sent_at else None}
            for r in s.recipients
        ],
    }


def _arch(db: Session, ctx: CompanyContext, archive_id: str) -> DocumentArchive:
    return get_in_company(db, DocumentArchive, archive_id, ctx.company.id, "Arquivo")


@router.get("", summary="Listar o arquivo digital (filtros por módulo, tipo, ano e mês)")
def list_archive(
    module: str | None = Query(None, description="VENDAS | COMPRAS"),
    kind: str | None = Query(None, description="sales | purchase | receipt | payment"),
    year: int | None = Query(None, ge=2000, le=9999),
    month: int | None = Query(None, ge=1, le=12),
    q: str | None = Query(None, description="nº do documento ou nome do parceiro"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    rows = svc.list_archives(db, ctx.company.id, module=module, kind=kind, year=year, month=month,
                             q=q, limit=limit, offset=offset)
    return [_arch_out(a) for a in rows]


@router.get("/export", summary="Exportar o arquivo de um período em ZIP (pastas ano/mês + manifesto)")
def export_archive(
    year: int = Query(..., ge=2000, le=9999),
    month: int | None = Query(None, ge=1, le=12),
    module: str | None = Query(None, description="VENDAS | COMPRAS"),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    data = svc.build_zip(db, ctx.company.id, year=year, month=month, module=module)
    suffix = f"{year}" + (f"-{month:02d}" if month else "") + (f"-{module}" if module else "")
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="arquivo_{suffix}.zip"'})


@router.get("/{archive_id}", summary="Consultar um documento do arquivo")
def get_archive(archive_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _arch_out(_arch(db, ctx, archive_id))


@router.get("/{archive_id}/pdf", summary="Descarregar o PDF arquivado")
def get_archive_pdf(archive_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    a = _arch(db, ctx, archive_id)
    return Response(content=svc.get_pdf(a), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{a.filename}"'})


@router.get("/{archive_id}/shares", summary="Listar os links de validação de um documento")
def list_shares(archive_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    a = _arch(db, ctx, archive_id)
    return [_share_out(s) for s in a.shares]


@router.post("/{archive_id}/shares", status_code=201, summary="Gerar um link público de validação (com expiração e acesso)")
def create_share(archive_id: str, data: ShareCreateIn, ctx: CompanyContext = Depends(SHARE), db: Session = Depends(get_db)):
    a = _arch(db, ctx, archive_id)
    expires_at = utcnow() + timedelta(hours=data.expires_in_hours) if data.expires_in_hours else None
    share = svc.create_share(db, ctx, a, visibility=data.visibility, expires_at=expires_at,
                             emails=data.emails, note=data.note, send=data.send)
    db.commit()
    db.refresh(share)
    return _share_out(share)


@router.post("/shares/{share_id}/revoke", summary="Revogar um link de validação")
def revoke_share(share_id: str, ctx: CompanyContext = Depends(SHARE), db: Session = Depends(get_db)):
    share = get_in_company(db, DocumentShare, share_id, ctx.company.id, "Partilha")
    svc.revoke_share(db, share)
    db.commit()
    db.refresh(share)
    return _share_out(share)
