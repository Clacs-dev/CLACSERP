"""Arquivo digital de documentos fiscais (Vendas e Compras) + links públicos de validação.

Arquiva, por ano/mês e tipo, uma cópia PDF imutável de cada documento fiscal emitido, com o
`sha256` do conteúdo (integridade — DP 71/23, art. 26.º/27.º). Exporta o período em ZIP com
as pastas e um manifesto. Gera links públicos (com expiração e controlo de acesso) para
qualquer pessoa consultar e validar um documento.
"""

from __future__ import annotations

import csv
import io
import secrets
import zipfile
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.deps import CompanyContext
from app.core.errors import AppError
from app.models import Company, OpenItem, Settlement
from app.models.archive import DocumentArchive, DocumentShare, DocumentShareRecipient
from app.models.base import utcnow
from app.services import email as email_svc
from app.services import fiscal_print, sales_print
from app.services.archive_storage import get_storage, sha256_hex, storage_key

ZERO = Decimal(0)
MODULE_FOR = {"sales": "VENDAS", "receipt": "VENDAS", "purchase": "COMPRAS", "payment": "COMPRAS"}


# ---------------------------------------------------------------------------
# Arquivamento
# ---------------------------------------------------------------------------
def _upsert(db: Session, *, tenant_id, company_id, kind, source_id, doc_type, doc_number,
            party_id, party_name, party_nif, issue_date, currency, total, pdf, fiscal_hash=None) -> DocumentArchive:
    module = MODULE_FOR[kind]
    key = storage_key(company_id, issue_date.year, issue_date.month, doc_type, doc_number or source_id)
    blob = get_storage().put(key, pdf)
    row = db.scalar(select(DocumentArchive).where(
        DocumentArchive.company_id == company_id, DocumentArchive.kind == kind,
        DocumentArchive.source_id == source_id))
    values = dict(
        module=module, kind=kind, source_id=source_id, doc_type=doc_type, doc_number=doc_number or source_id,
        party_id=party_id, party_name=party_name, party_nif=party_nif, issue_date=issue_date,
        year=issue_date.year, month=issue_date.month, currency=currency or "AOA", total=total or ZERO,
        filename=f"{(doc_number or source_id).replace('/', '-').replace(' ', '-')}.pdf",
        content_type="application/pdf", sha256=sha256_hex(pdf), size=len(pdf), fiscal_hash=fiscal_hash,
        storage_backend=blob.backend, storage_key=key, content=blob.content,
    )
    if row is None:
        row = DocumentArchive(tenant_id=tenant_id, company_id=company_id, **values)
        db.add(row)
    else:
        for k, v in values.items():
            setattr(row, k, v)
    db.flush()
    return row


def archive_sales_document(db: Session, company: Company, doc) -> DocumentArchive:
    pdf = sales_print.build_document_pdf(company, doc)
    return _upsert(
        db, tenant_id=company.tenant_id, company_id=company.id, kind="sales", source_id=doc.id,
        doc_type=doc.doc_type, doc_number=doc.doc_number, party_id=doc.customer_id,
        party_name=doc.customer_name, party_nif=doc.customer_nif, issue_date=doc.issue_date,
        currency=doc.currency, total=doc.total, pdf=pdf, fiscal_hash=doc.hash,
    )


def archive_settlement(db: Session, company: Company, settlement, *, party_nif: str | None) -> DocumentArchive:
    allocs: list[tuple[str, Decimal]] = []
    for a in settlement.allocations:
        item = db.get(OpenItem, a.open_item_id)
        allocs.append((item.source_doc_number if item else "—", a.amount))
    pdf = fiscal_print.build_settlement_pdf(
        company, kind=settlement.kind, doc_number=settlement.doc_number,
        date_str=settlement.settlement_date.strftime("%d/%m/%Y"),
        party_label="Cliente" if settlement.kind == "receipt" else "Fornecedor",
        party_name=settlement.party_name, party_nif=party_nif, currency=settlement.currency,
        amount=settlement.amount, allocated=settlement.allocated_amount, method=settlement.method,
        reference=settlement.reference, allocations=allocs,
    )
    doc_type = "RC" if settlement.kind == "receipt" else "PG"
    return _upsert(
        db, tenant_id=company.tenant_id, company_id=company.id, kind=settlement.kind, source_id=settlement.id,
        doc_type=doc_type, doc_number=settlement.doc_number, party_id=settlement.party_id,
        party_name=settlement.party_name, party_nif=party_nif, issue_date=settlement.settlement_date,
        currency=settlement.currency, total=settlement.amount, pdf=pdf,
    )


def archive_purchase_invoice(db: Session, company: Company, invoice, supplier) -> DocumentArchive:
    pdf = fiscal_print.build_purchase_invoice_pdf(company, invoice, supplier)
    return _upsert(
        db, tenant_id=company.tenant_id, company_id=company.id, kind="purchase", source_id=invoice.id,
        doc_type="VFT", doc_number=invoice.doc_number, party_id=invoice.supplier_id,
        party_name=supplier.legal_name, party_nif=supplier.nif, issue_date=invoice.invoice_date,
        currency=invoice.currency, total=invoice.total, pdf=pdf,
    )


def get_pdf(archive: DocumentArchive) -> bytes:
    return get_storage().get(archive)


# ---------------------------------------------------------------------------
# Consulta e exportação
# ---------------------------------------------------------------------------
def list_archives(db: Session, company_id: str, *, module=None, kind=None, year=None, month=None,
                  q=None, limit=100, offset=0):
    stmt = select(DocumentArchive).where(DocumentArchive.company_id == company_id)
    if module:
        stmt = stmt.where(DocumentArchive.module == module)
    if kind:
        stmt = stmt.where(DocumentArchive.kind == kind)
    if year:
        stmt = stmt.where(DocumentArchive.year == year)
    if month:
        stmt = stmt.where(DocumentArchive.month == month)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(DocumentArchive.doc_number.ilike(like) | DocumentArchive.party_name.ilike(like))
    stmt = stmt.order_by(DocumentArchive.issue_date.desc(), DocumentArchive.doc_number.desc())
    return db.scalars(stmt.limit(limit).offset(offset)).all()


def build_zip(db: Session, company_id: str, *, year: int, month: int | None = None, module: str | None = None) -> bytes:
    rows = list_archives(db, company_id, module=module, year=year, month=month, limit=100000)
    buf = io.BytesIO()
    man = io.StringIO()
    writer = csv.writer(man, delimiter=";")
    writer.writerow(["modulo", "tipo", "numero", "data", "parceiro", "nif", "moeda", "total", "sha256", "ficheiro"])
    sums = io.StringIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for a in rows:
            try:
                data = get_pdf(a)
            except FileNotFoundError:
                continue
            path = a.storage_key.split("/", 1)[1] if "/" in a.storage_key else a.storage_key  # tira o id da empresa
            zf.writestr(path, data)
            writer.writerow([a.module, a.doc_type, a.doc_number, a.issue_date.isoformat(), a.party_name or "",
                             a.party_nif or "", a.currency, f"{a.total}", a.sha256, path])
            sums.write(f"{a.sha256}  {path}\n")
        zf.writestr("MANIFESTO.csv", man.getvalue())
        zf.writestr("SHA256SUMS.txt", sums.getvalue())
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Links públicos de validação
# ---------------------------------------------------------------------------
def _token() -> str:
    return secrets.token_urlsafe(32)[:48]


def public_link(token: str) -> str:
    s = get_settings()
    base = (s.public_base_url or s.app_base_url).rstrip("/")
    return f"{base}/api/v1/public/d/{token}"


def create_share(db: Session, ctx: CompanyContext, archive: DocumentArchive, *, visibility: str,
                 expires_at: datetime | None, emails: list[str] | None, note: str | None, send: bool = True) -> DocumentShare:
    visibility = (visibility or "public").lower()
    if visibility not in ("public", "restricted"):
        raise AppError("archive.visibility", "Visibilidade inválida (public|restricted).", 422, "visibility")
    emails = [e.strip().lower() for e in (emails or []) if e and e.strip()]
    if visibility == "restricted" and not emails:
        raise AppError("archive.emails_required", "Indique pelo menos um email para o acesso restrito.", 422, "emails")
    share = DocumentShare(
        tenant_id=ctx.company.tenant_id, company_id=ctx.company.id, archive_id=archive.id,
        token=_token(), visibility=visibility, expires_at=expires_at, note=note, created_by=ctx.user.id,
    )
    db.add(share)
    db.flush()
    for addr in dict.fromkeys(emails):  # únicos, ordem preservada
        rcpt = DocumentShareRecipient(share_id=share.id, email=addr, token=_token(), created_at=utcnow())
        db.add(rcpt)
        db.flush()
        if send:
            _email_share(db, addr, archive, rcpt.token)
            rcpt.sent_at = utcnow()
    # No modo público, se forem indicados emails, enviamos-lhes o link público (apenas aviso).
    if visibility == "public" and emails and send:
        for addr in dict.fromkeys(emails):
            _email_share(db, addr, archive, share.token)
    return share


def revoke_share(db: Session, share: DocumentShare) -> DocumentShare:
    if share.revoked_at is None:
        share.revoked_at = utcnow()
    return share


def _expired(share: DocumentShare) -> bool:
    if not share.expires_at:
        return False
    exp = share.expires_at
    if exp.tzinfo is None:  # SQLite devolve datetimes naive; assume-se UTC
        exp = exp.replace(tzinfo=timezone.utc)
    return exp < utcnow()


def resolve_public(db: Session, token: str) -> dict:
    """Resolve um token público. Devolve o estado de acesso ao documento.

    - token de destinatário (acesso restrito): acesso concedido.
    - token de partilha pública: acesso concedido.
    - token de partilha restrita: acesso negado, é preciso pedir por email autorizado.
    """
    rcpt = db.scalar(select(DocumentShareRecipient).where(DocumentShareRecipient.token == token))
    if rcpt is not None:
        share = db.get(DocumentShare, rcpt.share_id)
        return _state(db, share, rcpt)
    share = db.scalar(select(DocumentShare).where(DocumentShare.token == token))
    if share is not None:
        return _state(db, share, None)
    raise AppError("archive.not_found", "Link inválido.", 404)


def _state(db: Session, share: DocumentShare | None, rcpt: DocumentShareRecipient | None) -> dict:
    if share is None:
        raise AppError("archive.not_found", "Link inválido.", 404)
    if share.revoked_at is not None:
        raise AppError("archive.revoked", "Este link foi revogado.", 410)
    if _expired(share):
        raise AppError("archive.expired", "Este link expirou.", 410)
    archive = db.get(DocumentArchive, share.archive_id)
    restricted_wall = share.visibility == "restricted" and rcpt is None
    return {"share": share, "recipient": rcpt, "archive": archive, "restricted_wall": restricted_wall}


def register_view(db: Session, share: DocumentShare, rcpt: DocumentShareRecipient | None) -> None:
    share.view_count += 1
    share.last_viewed_at = utcnow()
    if rcpt is not None:
        rcpt.view_count += 1
        rcpt.last_viewed_at = utcnow()


def request_access(db: Session, token: str, email: str) -> None:
    """Pedido de acesso a uma partilha restrita: reenvia o link pessoal se o email for autorizado.
    Não revela se o email existe (resposta genérica no endpoint)."""
    share = db.scalar(select(DocumentShare).where(DocumentShare.token == token))
    if share is None or share.revoked_at is not None or _expired(share) or share.visibility != "restricted":
        return
    addr = (email or "").strip().lower()
    rcpt = db.scalar(select(DocumentShareRecipient).where(
        DocumentShareRecipient.share_id == share.id, DocumentShareRecipient.email == addr))
    if rcpt is None:
        return
    archive = db.get(DocumentArchive, share.archive_id)
    _email_share(db, addr, archive, rcpt.token)
    rcpt.sent_at = utcnow()


def validation_payload(db: Session, archive: DocumentArchive) -> dict:
    company = db.get(Company, archive.company_id)
    content = None
    try:
        content = get_pdf(archive)
    except FileNotFoundError:
        pass
    settlement = db.get(Settlement, archive.source_id) if archive.kind in ("receipt", "payment") else None
    reversed_ = settlement is not None and settlement.status == "reversed"
    integrity = bool(content) and sha256_hex(content) == archive.sha256
    return {
        "emitente": company.legal_name if company else None,
        "emitente_nif": company.nif if company else None,
        "modulo": archive.module,
        "tipo": archive.doc_type,
        "numero": archive.doc_number,
        "data": archive.issue_date.isoformat(),
        "parceiro": archive.party_name,
        "parceiro_nif": archive.party_nif,
        "moeda": archive.currency,
        "total": str(archive.total),
        "sha256": archive.sha256,
        "assinatura": archive.fiscal_hash,
        "integridade_ok": integrity,
        "estornado": reversed_,
        "data_estorno": settlement.reversal_date.isoformat() if reversed_ else None,
    }


def _email_share(db: Session, to: str, archive: DocumentArchive, token: str) -> None:
    link = public_link(token)
    email_svc.send_after_commit(
        db, to,
        f"Documento {archive.doc_type} {archive.doc_number} — validação",
        f"Pode consultar e validar o documento {archive.doc_type} {archive.doc_number} em:\n{link}\n",
    )


def email_receipt(db: Session, to: str, company: Company, archive: DocumentArchive, pdf: bytes) -> None:
    email_svc.send_after_commit(
        db, to,
        f"Recibo {archive.doc_number} — {company.legal_name}",
        f"Em anexo o recibo {archive.doc_number} no valor de {archive.total} {archive.currency}.\n",
        attachments=[(archive.filename, pdf, "application/pdf")],
    )
