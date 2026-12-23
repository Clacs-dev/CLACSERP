from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.models import DocumentSeries, FiscalYear
from app.services import audit


@dataclass(frozen=True)
class AllocatedNumber:
    series_id: str
    number: int
    formatted: str  # ex.: "FT A2026/15"


def format_number(doc_type: str, code: str, fiscal_year: int, number: int) -> str:
    return f"{doc_type} {code}{fiscal_year}/{number}"


def resolve_fiscal_year(db: Session, company_id: str, year: int) -> FiscalYear | None:
    """Exercício concreto correspondente ao ano (se já tiver sido criado)."""
    return db.scalar(select(FiscalYear).where(
        FiscalYear.company_id == company_id, FiscalYear.code == str(year)))


def assert_year_open(fy: FiscalYear | None) -> None:
    """A série só numera/abre se o exercício concreto (quando existe) estiver aberto."""
    if fy is not None and fy.status != "open":
        raise AppError("series.fiscal_year_closed",
                       f"O exercício {fy.code} está fechado; não é possível numerar nem abrir séries.", 409)


def ensure_series(db: Session, company_id: str, tenant_id: str, doc_type: str, fiscal_year: int, code: str = "A",
                  user_id: str | None = None) -> str:
    """Devolve o id da série aberta do tipo/exercício (a «por defeito» primeiro), criando a primeira se não houver.

    Se alguém fechou todas as séries, não se abre outra sozinho: é uma decisão de quem gere as séries.
    """
    rows = db.execute(
        select(DocumentSeries.id, DocumentSeries.status).where(
            DocumentSeries.company_id == company_id,
            DocumentSeries.doc_type == doc_type,
            DocumentSeries.fiscal_year == fiscal_year,
        ).order_by(DocumentSeries.is_default.desc(), DocumentSeries.code)
    ).all()
    for row in rows:
        if row.status == "open":
            return row.id
    if rows:
        raise AppError("series.all_closed",
                       f"As séries {doc_type} de {fiscal_year} estão fechadas. Crie uma nova série.", 409, "series_id")
    fy = resolve_fiscal_year(db, company_id, fiscal_year)
    assert_year_open(fy)
    series = DocumentSeries(
        tenant_id=tenant_id, company_id=company_id, doc_type=doc_type, code=code,
        fiscal_year=fiscal_year, fiscal_year_id=fy.id if fy else None, is_default=True,
    )
    db.add(series)
    db.flush()
    audit.record(db, action="create", entity="document_series", entity_id=series.id, tenant_id=tenant_id,
                 company_id=company_id, user_id=user_id,
                 changes={"doc_type": doc_type, "code": code, "fiscal_year": fiscal_year, "automatic": True})
    return series.id


def allocate_number(db: Session, series_id: str, company_id: str) -> AllocatedNumber:
    """Reserva o próximo número de forma atómica (um único UPDATE ... RETURNING).

    Corre dentro da transacção do documento que o usa: se essa transacção falhar, o número
    não é consumido, por isso a numeração não tem buracos nem duplicados (§13.3).
    """
    # O exercício concreto é autoritativo: se estiver fechado, não se numera (antes de consumir número).
    meta = db.execute(
        select(DocumentSeries.fiscal_year, DocumentSeries.fiscal_year_id)
        .where(DocumentSeries.id == series_id, DocumentSeries.company_id == company_id)
    ).one_or_none()
    if meta is not None:
        fy = db.get(FiscalYear, meta.fiscal_year_id) if meta.fiscal_year_id else None
        if fy is None:
            fy = resolve_fiscal_year(db, company_id, meta.fiscal_year)
        assert_year_open(fy)

    row = db.execute(
        update(DocumentSeries)
        .where(
            DocumentSeries.id == series_id,
            DocumentSeries.company_id == company_id,
            DocumentSeries.status == "open",
        )
        .values(next_number=DocumentSeries.next_number + 1)
        .returning(
            DocumentSeries.next_number, DocumentSeries.doc_type, DocumentSeries.code, DocumentSeries.fiscal_year
        )
        .execution_options(synchronize_session=False)
    ).one_or_none()
    if row is None:
        raise AppError("series.unavailable", "Série inexistente ou fechada.", 409)
    number = row.next_number - 1
    return AllocatedNumber(series_id, number, format_number(row.doc_type, row.code, row.fiscal_year, number))
