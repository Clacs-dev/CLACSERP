from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.catalog import DOCUMENT_TYPES
from app.core.database import get_db
from app.core.deps import CompanyContext, get_current_user, require_permission
from app.core.errors import AppError
from app.models import DocumentSeries, User
from app.schemas.admin import SeriesCreate, SeriesOut, SeriesUpdate
from app.services import audit
from app.services import series as series_svc

router = APIRouter(tags=["Administração — Séries documentais"])


@router.get("/document-types", response_model=dict[str, str], summary="Listar tipos de documento")
def document_types(_: User = Depends(get_current_user)):
    return DOCUMENT_TYPES


@router.get("/series", response_model=list[SeriesOut], summary="Listar séries documentais")
def list_series(
    doc_type: str | None = None,
    fiscal_year: int | None = None,
    status_: str | None = Query(default=None, alias="status"),
    ctx: CompanyContext = Depends(require_permission("admin.series.read")),
    db: Session = Depends(get_db),
):
    query = select(DocumentSeries).where(DocumentSeries.company_id == ctx.company.id)
    if doc_type:
        query = query.where(DocumentSeries.doc_type == doc_type)
    if fiscal_year:
        query = query.where(DocumentSeries.fiscal_year == fiscal_year)
    if status_:
        query = query.where(DocumentSeries.status == status_)
    return db.scalars(
        query.order_by(DocumentSeries.fiscal_year.desc(), DocumentSeries.doc_type, DocumentSeries.code)
    ).all()


@router.post("/series", response_model=SeriesOut, status_code=status.HTTP_201_CREATED, summary="Criar série documental")
def create_series(
    data: SeriesCreate,
    ctx: CompanyContext = Depends(require_permission("admin.series.write")),
    db: Session = Depends(get_db),
):
    doc_type = data.doc_type.value  # enum validado contra o catálogo
    code = data.code.upper()
    duplicate = db.scalar(
        select(DocumentSeries.id).where(
            DocumentSeries.company_id == ctx.company.id,
            DocumentSeries.doc_type == doc_type,
            DocumentSeries.code == code,
            DocumentSeries.fiscal_year == data.fiscal_year,
        )
    )
    if duplicate:
        raise AppError("series.duplicate", "Já existe esta série para o tipo e exercício.", 409, "code")

    # Liga ao exercício concreto (se existir) e recusa abrir série num exercício fechado.
    fy = series_svc.resolve_fiscal_year(db, ctx.company.id, data.fiscal_year)
    series_svc.assert_year_open(fy)

    if data.is_default:
        db.execute(
            update(DocumentSeries)
            .where(
                DocumentSeries.company_id == ctx.company.id,
                DocumentSeries.doc_type == doc_type,
                DocumentSeries.fiscal_year == data.fiscal_year,
            )
            .values(is_default=False)
        )
    series = DocumentSeries(
        **data.model_dump(exclude={"doc_type", "code"}),
        doc_type=doc_type,
        code=code,
        fiscal_year_id=fy.id if fy else None,
        tenant_id=ctx.company.tenant_id,
        company_id=ctx.company.id,
        created_by=ctx.user.id,
        updated_by=ctx.user.id,
    )
    db.add(series)
    db.flush()
    audit.record(
        db, action="create", entity="document_series", entity_id=series.id, tenant_id=ctx.company.tenant_id,
        company_id=ctx.company.id, user_id=ctx.user.id, changes={**data.model_dump(), "doc_type": doc_type, "code": code},
    )
    db.commit()
    return series


@router.patch("/series/{series_id}", response_model=SeriesOut,
              summary="Editar série (descrição, por defeito, próximo número)")
def update_series(
    series_id: str,
    data: SeriesUpdate,
    ctx: CompanyContext = Depends(require_permission("admin.series.write")),
    db: Session = Depends(get_db),
):
    series = db.get(DocumentSeries, series_id)
    if series is None or series.company_id != ctx.company.id:
        raise AppError("series.not_found", "Série não encontrada.", 404)
    if series.status == "closed":
        raise AppError("series.closed", "Série fechada não pode ser alterada.", 409)

    changes = data.model_dump(exclude_unset=True)
    before = {"description": series.description, "is_default": series.is_default, "next_number": series.next_number}

    if "next_number" in changes:
        # Só pode avançar: recuar reutilizaria números já emitidos.
        if changes["next_number"] < series.next_number:
            raise AppError("series.next_number",
                           f"O próximo número só pode avançar (atual {series.next_number}).", 409, "next_number")
        series.next_number = changes["next_number"]

    if "description" in changes:
        series.description = changes["description"]

    if changes.get("is_default") is True:
        db.execute(
            update(DocumentSeries)
            .where(
                DocumentSeries.company_id == ctx.company.id,
                DocumentSeries.doc_type == series.doc_type,
                DocumentSeries.fiscal_year == series.fiscal_year,
                DocumentSeries.id != series.id,
            )
            .values(is_default=False)
        )
        series.is_default = True
    elif changes.get("is_default") is False:
        series.is_default = False

    series.updated_by = ctx.user.id
    audit.record(
        db, action="update", entity="document_series", entity_id=series.id, tenant_id=ctx.company.tenant_id,
        company_id=ctx.company.id, user_id=ctx.user.id, changes=audit.diff(before, changes),
    )
    db.commit()
    return series


@router.post("/series/{series_id}/close", response_model=SeriesOut, summary="Fechar série (irreversível)")
def close_series(
    series_id: str,
    ctx: CompanyContext = Depends(require_permission("admin.series.write")),
    db: Session = Depends(get_db),
):
    series = db.get(DocumentSeries, series_id)
    if series is None or series.company_id != ctx.company.id:
        raise AppError("series.not_found", "Série não encontrada.", 404)
    if series.status == "closed":
        raise AppError("series.already_closed", "A série já está fechada.", 409)
    series.status = "closed"
    series.is_default = False
    series.updated_by = ctx.user.id
    audit.record(
        db, action="close", entity="document_series", entity_id=series.id, tenant_id=ctx.company.tenant_id,
        company_id=ctx.company.id, user_id=ctx.user.id, changes={"status": {"old": "open", "new": "closed"}},
    )
    db.commit()
    return series
