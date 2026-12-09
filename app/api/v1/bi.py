from datetime import date

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.core.errors import AppError
from app.services import bi as svc

router = APIRouter(prefix="/bi", tags=["Integrações e BI"])

READ = require_permission("bi.read")


@router.get("/dashboard", summary="Indicadores consolidados da empresa activa")
def dashboard(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return svc.dashboard(db, ctx)


@router.get("/sales-monthly", summary="Vendas líquidas por mês (série para gráficos)")
def sales_monthly(year: int | None = None, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return {"year": year or today().year, "months": svc.sales_monthly(db, ctx, year or today().year)}


@router.get("/events", summary="Eventos de integração (outbox)")
def events(
    only_pending: bool = Query(False),
    limit: int = Query(50, ge=1, le=500),
    ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db),
):
    return svc.events(db, ctx, limit, only_pending)


@router.get("/export/datasets", summary="Conjuntos de dados exportáveis")
def export_datasets(ctx: CompanyContext = Depends(READ)):
    return svc.export_datasets()


@router.get("/export/{dataset}.csv", summary="Exportar um conjunto de dados em CSV")
def export_csv(dataset: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    if dataset not in svc.export_datasets():
        raise AppError("bi.unknown_dataset", "Conjunto de dados desconhecido.", 404)
    content = svc.export_csv(db, ctx, dataset)
    filename = f"{dataset}-{date.today().isoformat()}.csv"
    return Response(content=content, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})
