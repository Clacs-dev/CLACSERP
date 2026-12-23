from datetime import date, datetime, time
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from app.schemas.common import ORMModel

Code = Annotated[str, Field(min_length=1, max_length=30, pattern=r"^[A-Za-z0-9_.\-]+$")]
Amount = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)]
Value = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=4)]


# ---------- Colaboradores ----------
class EmployeeIn(BaseModel):
    code: Code
    full_name: str = Field(min_length=2, max_length=200)
    national_id: str | None = Field(default=None, max_length=40)
    email: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=50)
    department: str | None = Field(default=None, max_length=100)
    position: str | None = Field(default=None, max_length=100)
    contract_type: Literal["permanent", "fixed_term", "service"] = "permanent"
    hire_date: date | None = None
    base_salary: Amount = Decimal(0)
    currency: str = Field(default="AOA", min_length=3, max_length=3)
    cost_center: str | None = Field(default=None, max_length=60)
    status: Literal["active", "inactive"] = "active"
    # omitidos: na criação usam-se os valores habituais; na edição ficam como estão
    work_days: str | None = Field(default=None, min_length=1, pattern="^1?2?3?4?5?6?7?$", description="Dias de trabalho, 1 = segunda. Habitual: 12345")
    daily_hours: Decimal | None = Field(default=None, gt=0, le=24, max_digits=4, decimal_places=2, description="Habitual: 8")
    vacation_days: int | None = Field(default=None, ge=0, le=365, description="Dias úteis de férias por ano. Habitual: 22")


class EmployeeComponentOut(ORMModel):
    id: str
    component_id: str
    value_override: Decimal | None


class EmployeeOut(ORMModel):
    id: str
    code: str
    full_name: str
    national_id: str | None
    email: str | None
    phone: str | None
    department: str | None
    position: str | None
    contract_type: str
    hire_date: date | None
    base_salary: Decimal
    currency: str
    cost_center: str | None
    status: str
    work_days: str
    daily_hours: Decimal
    vacation_days: int
    components: list[EmployeeComponentOut]


class ComponentItemIn(BaseModel):
    component_id: str
    value_override: Value | None = None


class EmployeeComponentsIn(BaseModel):
    components: list[ComponentItemIn] = []


# ---------- Componentes salariais ----------
class ComponentIn(BaseModel):
    code: Code
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["earning", "deduction"]
    method: Literal["fixed", "percent_base"]
    value: Value = Decimal(0)
    status: Literal["active", "inactive"] = "active"


class ComponentOut(ORMModel):
    id: str
    code: str
    name: str
    kind: str
    method: str
    value: Decimal
    status: str


# ---------- Processamento ----------
class RunIn(BaseModel):
    year: int = Field(ge=2000, le=2100)
    month: int = Field(ge=1, le=12)
    run_date: date | None = None
    notes: str | None = Field(default=None, max_length=300)


class PayslipLineOut(ORMModel):
    id: str
    code: str
    name: str
    kind: str
    amount: Decimal


class PayslipOut(ORMModel):
    id: str
    employee_id: str
    employee_code: str | None
    employee_name: str | None
    base_salary: Decimal
    gross: Decimal
    deductions: Decimal
    net: Decimal
    lines: list[PayslipLineOut]


class RunOut(ORMModel):
    id: str
    year: int
    month: int
    status: str
    run_date: date
    notes: str | None
    total_gross: Decimal
    total_deductions: Decimal
    total_net: Decimal
    payslips: list[PayslipOut]


class RunSummaryOut(ORMModel):
    id: str
    year: int
    month: int
    status: str
    run_date: date
    total_gross: Decimal
    total_deductions: Decimal
    total_net: Decimal


class ReasonIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


# ---------- Contratos ----------
ContractType = Literal["permanent", "fixed_term", "service"]


class ContractIn(BaseModel):
    employee_id: str
    contract_type: ContractType
    start_date: date
    end_date: date | None = Field(default=None, description="Obrigatória nos contratos a prazo")
    trial_end_date: date | None = None
    position: str | None = Field(default=None, max_length=100)
    department: str | None = Field(default=None, max_length=100)
    base_salary: Amount
    notes: str | None = Field(default=None, max_length=500)


class ContractRenewIn(BaseModel):
    """O que se omitir passa do contrato anterior, menos a data de fim."""

    start_date: date | None = Field(default=None, description="Omitida: o dia a seguir ao fim. Antes do fim: altera as condições a partir daí")
    end_date: date | None = None
    contract_type: ContractType | None = None
    position: str | None = Field(default=None, max_length=100)
    department: str | None = Field(default=None, max_length=100)
    base_salary: Amount | None = None
    notes: str | None = Field(default=None, max_length=500)


class ContractEndIn(BaseModel):
    ended_on: date = Field(description="Último dia de trabalho")
    reason: str = Field(min_length=3, max_length=300)


class ContractOut(BaseModel):
    id: str
    employee_id: str
    employee_code: str
    employee_name: str
    contract_type: str
    status: Literal["scheduled", "active", "expired", "ended"]
    start_date: date
    end_date: date | None
    trial_end_date: date | None
    days_to_end: int | None
    position: str | None
    department: str | None
    base_salary: Decimal
    notes: str | None
    previous_id: str | None
    ended_on: date | None
    end_reason: str | None


# ---------- Férias, ausências e assiduidade ----------
class HolidayIn(BaseModel):
    day: date
    name: str = Field(min_length=2, max_length=100)


class HolidayOut(ORMModel):
    id: str
    day: date
    name: str


LeaveKind = Literal["vacation", "sick", "parental", "justified", "unjustified", "unpaid"]


class LeaveIn(BaseModel):
    employee_id: str
    kind: LeaveKind
    start_date: date
    end_date: date
    paid: bool | None = Field(default=None, description="Omitido: não se pagam só as faltas injustificadas e as licenças sem vencimento")
    notes: str | None = Field(default=None, max_length=300)


class LeaveOut(ORMModel):
    id: str
    employee_id: str
    kind: str
    start_date: date
    end_date: date
    days: int
    paid: bool
    status: str
    notes: str | None
    decided_by: str | None
    decided_at: datetime | None
    decision_reason: str | None


class LeaveDecisionIn(BaseModel):
    decision: Literal["approved", "rejected"]
    reason: str | None = Field(default=None, max_length=300)


class EntitlementIn(BaseModel):
    days: int = Field(ge=0, le=365)
    notes: str | None = Field(default=None, max_length=300)


class VacationBalanceOut(BaseModel):
    employee_id: str
    year: int
    entitled: int
    approved: int
    pending: int
    available: int


class AttendanceItemIn(BaseModel):
    employee_id: str
    day: date
    check_in: time
    check_out: time = Field(description="Se for antes da entrada, conta como saída no dia seguinte")
    break_minutes: int = Field(default=0, ge=0, le=720)
    notes: str | None = Field(default=None, max_length=300)


class AttendanceIn(BaseModel):
    records: list[AttendanceItemIn] = Field(min_length=1, max_length=500)


class AttendanceOut(ORMModel):
    id: str
    employee_id: str
    day: date
    check_in: time
    check_out: time
    break_minutes: int
    worked_minutes: int
    notes: str | None


class AttendanceSummaryOut(BaseModel):
    employee_id: str
    employee_code: str
    employee_name: str
    work_days: int
    days_present: int
    leave_days: dict[str, int]
    unexplained_days: list[date]
    worked_hours: Decimal
    overtime_hours: Decimal


# ---------- Avaliação e formação ----------
Score = Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]


class AppraisalLineIn(BaseModel):
    criterion: str = Field(min_length=2, max_length=200)
    weight: Annotated[Decimal, Field(gt=0, le=100, max_digits=5, decimal_places=2)] = Decimal(1)
    score: Score
    comment: str | None = Field(default=None, max_length=500)


class AppraisalIn(BaseModel):
    employee_id: str
    period_start: date
    period_end: date
    reviewer: str = Field(min_length=2, max_length=200)
    strengths: str | None = Field(default=None, max_length=1000)
    improvements: str | None = Field(default=None, max_length=1000)
    goals: str | None = Field(default=None, max_length=1000)
    lines: list[AppraisalLineIn] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def _dates(self):
        if self.period_end < self.period_start:
            raise ValueError("O fim do período é anterior ao início.")
        return self


class AppraisalLineOut(ORMModel):
    criterion: str
    weight: Decimal
    score: Decimal
    comment: str | None


class AppraisalOut(ORMModel):
    id: str
    employee_id: str
    period_start: date
    period_end: date
    reviewer: str
    status: str
    score: Decimal
    strengths: str | None
    improvements: str | None
    goals: str | None
    closed_at: datetime | None
    lines: list[AppraisalLineOut]


class TrainingIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    provider: str | None = Field(default=None, max_length=200)
    location: str | None = Field(default=None, max_length=200)
    start_date: date
    end_date: date
    hours: Annotated[Decimal, Field(ge=0, max_digits=7, decimal_places=2)] = Decimal(0)
    cost: Amount = Decimal(0)
    currency: str = Field(default="AOA", min_length=3, max_length=3)
    notes: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _dates(self):
        if self.end_date < self.start_date:
            raise ValueError("A formação acaba antes de começar.")
        return self


class ParticipantIn(BaseModel):
    employee_id: str
    status: Literal["enrolled", "completed", "missed"] = "enrolled"
    score: Score | None = None
    certificate: str | None = Field(default=None, max_length=100)
    valid_until: date | None = Field(default=None, description="Validade do certificado")


class ParticipantsIn(BaseModel):
    participants: list[ParticipantIn] = Field(max_length=500)


class ParticipantOut(ORMModel):
    employee_id: str
    status: str
    score: Decimal | None
    certificate: str | None
    valid_until: date | None


class TrainingOut(ORMModel):
    id: str
    title: str
    provider: str | None
    location: str | None
    start_date: date
    end_date: date
    hours: Decimal
    cost: Decimal
    currency: str
    status: str
    notes: str | None
    participants: list[ParticipantOut]


class CertificateOut(BaseModel):
    employee_id: str
    employee_name: str
    training_id: str
    title: str
    certificate: str | None
    valid_until: date
    days_to_end: int
