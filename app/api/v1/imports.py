"""Importação de dados por Excel ou CSV."""

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import CompanyContext, require_permission
from app.core.errors import AppError
from app.services import imports as svc

router = APIRouter(prefix="/imports", tags=["Importação"])

MAX_BYTES = 5 * 1024 * 1024
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class ImportIssue(BaseModel):
    row: int
    column: str | None
    message: str


class ImportOut(BaseModel):
    dataset: str
    dry_run: bool
    saved: bool
    rows: int
    created: int
    updated: int
    unchanged: int
    movement_ids: list[str]
    error_count: int
    errors: list[ImportIssue]


def _routes(name: str) -> None:
    title, allowed = svc.DATASETS[name].title.lower(), require_permission(svc.PERMISSIONS[name])

    @router.get(f"/{name}/template", response_class=Response, name=f"template_{name}", summary=f"Modelo Excel: {title}")
    def _template(ctx: CompanyContext = Depends(allowed)):
        return Response(svc.template(name), media_type=XLSX,
                        headers={"Content-Disposition": f'attachment; filename="modelo-{name}.xlsx"'})

    @router.post(f"/{name}", response_model=ImportOut, name=f"import_{name}", summary=f"Importar {title}",
                 responses={422: {"description": "Há erros: nada foi gravado"}})
    def _import(
        response: Response,
        file: UploadFile = File(...),
        dry_run: bool = Query(True, description="Só verifica. Para gravar: false"),
        update: bool = Query(False, description="Actualiza os que já existem, em vez de dar erro"),
        ctx: CompanyContext = Depends(allowed), db: Session = Depends(get_db),
    ):
        content = file.file.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise AppError("imports.size", "O ficheiro excede 5 MB.", 413, "file")
        out = svc.run(db, ctx, name, file.filename or "ficheiro", content, dry_run=dry_run, update=update)
        if out["saved"]:
            db.commit()
        else:
            db.rollback()
            out["movement_ids"] = []  # os rascunhos não ficaram gravados
            if not dry_run:
                response.status_code = 422
        return out


for _name in svc.DATASETS:
    _routes(_name)
