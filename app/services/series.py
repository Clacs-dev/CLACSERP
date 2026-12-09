from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.models import DocumentSeries


@dataclass(frozen=True)
class AllocatedNumber:
    series_id: str
    number: int
    formatted: str  # ex.: "FT A2026/15"


def format_number(doc_type: str, code: str, fiscal_year: int, number: int) -> str:
    return f"{doc_type} {code}{fiscal_year}/{number}"


def ensure_series(db: Session, company_id: str, tenant_id: str, doc_type: str, fiscal_year: int, code: str = "A") -> str:
    """Devolve o id de uma série aberta para o tipo/exercício, criando-a se não existir.

    Usado por movimentos internos (MOV, TRF) que não exigem configuração prévia de série.
    """
    series_id = db.scalar(
        select(DocumentSeries.id).where(
            DocumentSeries.company_id == company_id,
            DocumentSeries.doc_type == doc_type,
            DocumentSeries.fiscal_year == fiscal_year,
            DocumentSeries.status == "open",
        )
    )
    if series_id:
        return series_id
    series = DocumentSeries(
        tenant_id=tenant_id, company_id=company_id, doc_type=doc_type, code=code,
        fiscal_year=fiscal_year, is_default=True,
    )
    db.add(series)
    db.flush()
    return series.id


def allocate_number(db: Session, series_id: str, company_id: str) -> AllocatedNumber:
    """Reserva o próximo número de forma atómica (um único UPDATE ... RETURNING).

    Corre dentro da transacção do documento que o usa: se essa transacção falhar, o número
    não é consumido, por isso a numeração não tem buracos nem duplicados (§13.3).
    """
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
