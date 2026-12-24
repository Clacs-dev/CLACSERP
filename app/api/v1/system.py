from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_tenant_admin
from app.models import User
from app.schemas.platform import SystemStatus
from app.services import monitoring

router = APIRouter(prefix="/system", tags=["Sistema"])


@router.get("/status", response_model=SystemStatus, summary="Estado do serviço: base, email, tarefas, cópias e erros")
def status(request: Request, admin: User = Depends(require_tenant_admin), db: Session = Depends(get_db)):
    return monitoring.status(db, admin.tenant_id, request.app.version)
