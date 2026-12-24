from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, EmailStr, Field, field_validator

from app.schemas.common import ORMModel
from app.services.alerts import TYPES

Name = Annotated[str, Field(min_length=2, max_length=100)]


# ---------- Alertas ----------
class AlertRuleIn(BaseModel):
    name: Name
    types: list[str] = Field(min_length=1)
    recipients: list[EmailStr] = Field(min_length=1, max_length=20)
    frequency: Literal["daily", "weekly"] = "daily"
    weekday: int = Field(default=1, ge=1, le=7, description="1 = segunda-feira; só conta em weekly")
    hour: int = Field(default=7, ge=0, le=23, description="Hora de Luanda")
    days_ahead: int = Field(default=30, ge=0, le=365, description="Antecedência para contratos e certificados")
    active: bool = True

    @field_validator("types")
    @classmethod
    def _known(cls, value: list[str]) -> list[str]:
        unknown = [t for t in value if t not in TYPES]
        if unknown:
            raise ValueError(f"Tipos desconhecidos: {', '.join(unknown)}. Use: {', '.join(TYPES)}.")
        return list(dict.fromkeys(value))

    @field_validator("recipients")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(v.lower() for v in value))


class AlertRuleOut(ORMModel):
    id: str
    name: str
    types: list[str]
    recipients: list[str]
    frequency: str
    weekday: int
    hour: int
    days_ahead: int
    active: bool
    next_run_at: datetime | None


class AlertTypeOut(BaseModel):
    code: str
    title: str
    permission: str


class AlertOptions(BaseModel):
    types: list[AlertTypeOut]
    email_configured: bool  # sem servidor de email configurado, nada é enviado


class AlertPreview(BaseModel):
    subject: str
    body: str
    counts: dict[str, int]
    total: int


class AlertRunOut(ORMModel):
    id: str
    rule_id: str
    created_at: datetime
    trigger: str
    status: str
    counts: dict[str, int]
    sent_to: list[str]
    error: str | None


# ---------- Relatórios ----------
class ReportFilter(BaseModel):
    field: str
    op: Literal["eq", "ne", "in", "contains", "gte", "lte", "empty", "period"]
    value: Any = None
    days: int | None = Field(default=None, description="Só com period = last_days ou next_days")


class ReportTotal(BaseModel):
    function: Literal["sum", "avg", "min", "max", "count"]
    field: str | None = Field(default=None, description="Dispensável em count")


class ReportSort(BaseModel):
    field: str
    direction: Literal["asc", "desc"] = "asc"


class ReportSpec(BaseModel):
    """Sem `group_by` nem `totals` é uma listagem (`columns` vazio = todas as colunas)."""

    columns: list[str] = Field(default=[], max_length=50)
    filters: list[ReportFilter] = Field(default=[], max_length=20)
    group_by: list[str] = Field(default=[], max_length=5, description="Campos; nas datas também `campo:month` e `campo:year`")
    totals: list[ReportTotal] = Field(default=[], max_length=10)
    sort: list[ReportSort] = Field(default=[], max_length=5)


class ReportRunIn(BaseModel):
    dataset: str
    definition: ReportSpec


class ReportIn(ReportRunIn):
    name: Name
    description: str | None = Field(default=None, max_length=300)
    shared: bool = False


class ReportOut(ORMModel):
    id: str
    name: str
    description: str | None
    dataset: str
    definition: ReportSpec
    shared: bool
    owner_id: str


class ReportFieldOut(BaseModel):
    name: str
    label: str
    kind: str


class ReportDatasetOut(BaseModel):
    code: str
    label: str
    fields: list[ReportFieldOut]


class ReportColumn(BaseModel):
    key: str
    label: str
    kind: str


class ReportResult(BaseModel):
    columns: list[ReportColumn]
    rows: list[dict[str, Any]]
    total: int


# ---------- Estado do serviço ----------
class SchedulerStatus(BaseModel):
    enabled: bool
    last_run_at: datetime | None


class BackupStatus(BaseModel):
    automatic: bool
    last_ok_at: datetime | None
    last_ok_rows: int | None
    last_ok_size: int | None
    last_failed_at: datetime | None


class RequestStatus(BaseModel):
    total: int
    server_errors: int


class EventStatus(BaseModel):
    pending: int
    with_error: int


class SystemStatus(BaseModel):
    version: str
    started_at: datetime
    database: str
    database_up_to_date: bool
    email_configured: bool
    scheduler: SchedulerStatus
    backup: BackupStatus
    requests: RequestStatus
    events: EventStatus
