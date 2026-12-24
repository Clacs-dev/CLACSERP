from typing import Literal

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from app.core.clock import today
from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.schemas.platform import ReportDatasetOut, ReportIn, ReportOut, ReportResult, ReportRunIn
from app.services import reports as svc

router = APIRouter(prefix="/reports", tags=["Relatórios configuráveis"])

READ = require_permission("bi.read")
WRITE = require_permission("bi.reports.write")
Format = Literal["json", "csv", "xlsx"]
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _answer(result: dict, fmt: str, limit: int, offset: int):
    if fmt == "json":
        return {**result, "rows": svc.json_rows(result["rows"][offset:offset + limit])}
    content, media = (svc.to_csv(result), "text/csv; charset=utf-8") if fmt == "csv" else (svc.to_xlsx(result), XLSX)
    return Response(content, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="relatorio-{today().isoformat()}.{fmt}"'})


@router.get("/datasets", response_model=list[ReportDatasetOut], summary="Dados disponíveis e os seus campos")
def datasets(ctx: CompanyContext = Depends(READ)):
    return [{"code": code, "label": d.label,
             "fields": [{"name": n, "label": f.label, "kind": f.kind} for n, f in d.fields.items()]}
            for code, d in svc.DATASETS.items() if ctx.has(d.permission)]


@router.post("/run", response_model=ReportResult, summary="Correr um relatório sem o guardar (JSON, CSV ou Excel)")
def run(data: ReportRunIn, format: Format = "json", limit: int = Query(200, ge=1, le=1000), offset: int = Query(0, ge=0),
        ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return _answer(svc.run(db, ctx, data.dataset, data.definition.model_dump()), format, limit, offset)


@router.get("", response_model=list[ReportOut], summary="Relatórios guardados: os meus e os partilhados")
def list_reports(ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return svc.visible(db, ctx)


@router.post("", response_model=ReportOut, status_code=status.HTTP_201_CREATED, summary="Guardar um relatório")
def create(data: ReportIn, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    report = svc.save(db, ctx, None, data.model_dump())
    db.commit()
    return report


@router.get("/{report_id}", response_model=ReportOut, summary="Consultar um relatório guardado")
def get(report_id: str, ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    return svc.get(db, ctx, report_id)


@router.put("/{report_id}", response_model=ReportOut, summary="Alterar um relatório guardado")
def update(report_id: str, data: ReportIn, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    report = svc.save(db, ctx, svc.get(db, ctx, report_id, to_change=True), data.model_dump())
    db.commit()
    return report


@router.delete("/{report_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Apagar um relatório guardado")
def delete(report_id: str, ctx: CompanyContext = Depends(WRITE), db: Session = Depends(get_db)):
    report = svc.get(db, ctx, report_id, to_change=True)
    svc.log(db, ctx, "delete", report)
    db.delete(report)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{report_id}/run", response_model=ReportResult, summary="Correr um relatório guardado (JSON, CSV ou Excel)")
def run_saved(report_id: str, format: Format = "json", limit: int = Query(200, ge=1, le=1000), offset: int = Query(0, ge=0),
              ctx: CompanyContext = Depends(READ), db: Session = Depends(get_db)):
    report = svc.get(db, ctx, report_id)
    return _answer(svc.run(db, ctx, report.dataset, report.definition), format, limit, offset)
