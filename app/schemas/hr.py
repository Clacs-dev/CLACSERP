from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field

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
