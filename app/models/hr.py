"""Modelos de Recursos Humanos (doc. mestre §10, Fase 7 — módulo de evolução).

Baseline técnica: colaboradores, componentes salariais configuráveis (abonos/descontos, valor fixo ou
percentagem do salário base) e processamento mensal que gera os recibos. As regras legais de retenções e
contribuições (INSS, IRT, etc.) são CONFIGURADAS como componentes e TÊM DE SER VALIDADAS com a legislação
laboral e fiscal angolana. A integração com Contabilidade/Tesouraria fica para depois da validação das contas.
"""

from datetime import date, datetime, time
from decimal import Decimal

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Time, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CompanyMixin, DecimalType, IdMixin, TimestampMixin, VersionMixin

ZERO = Decimal(0)


class Employee(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "hr_employees"
    __table_args__ = (UniqueConstraint("company_id", "code", name="uq_hr_employees_company_code"),)

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    national_id: Mapped[str | None] = mapped_column(String(40))
    email: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(50))
    department: Mapped[str | None] = mapped_column(String(100))
    position: Mapped[str | None] = mapped_column(String(100))
    contract_type: Mapped[str] = mapped_column(String(20), default="permanent", nullable=False)  # permanent|fixed_term|service
    hire_date: Mapped[date | None] = mapped_column(Date)
    base_salary: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="AOA", nullable=False)
    cost_center: Mapped[str | None] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)
    # Horário e férias. Os valores por omissão TÊM DE SER VALIDADOS com a Lei Geral do Trabalho.
    work_days: Mapped[str] = mapped_column(String(7), default="12345", server_default="12345", nullable=False)  # 1 = segunda
    daily_hours: Mapped[Decimal] = mapped_column(DecimalType(4, 2), default=Decimal(8), server_default="8", nullable=False)
    vacation_days: Mapped[int] = mapped_column(Integer, default=22, server_default="22", nullable=False)  # dias úteis por ano

    components: Mapped[list["EmployeeComponent"]] = relationship(
        back_populates="employee", cascade="all, delete-orphan", lazy="selectin"
    )


class SalaryComponent(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Abono ou desconto. `method`: fixed (valor) ou percent_base (percentagem do salário base)."""

    __tablename__ = "hr_salary_components"
    __table_args__ = (UniqueConstraint("company_id", "code", name="uq_hr_salary_components_company_code"),)

    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)    # earning | deduction
    method: Mapped[str] = mapped_column(String(12), nullable=False)  # fixed | percent_base
    value: Mapped[Decimal] = mapped_column(DecimalType(18, 4), default=ZERO, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="active", nullable=False)


class EmployeeComponent(IdMixin, Base):
    """Componente atribuído a um colaborador, com valor opcional que substitui o do catálogo."""

    __tablename__ = "hr_employee_components"
    __table_args__ = (UniqueConstraint("employee_id", "component_id", name="uq_hr_employee_components"),)

    employee_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_employees.id", ondelete="CASCADE"), index=True)
    component_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_salary_components.id"), nullable=False)
    value_override: Mapped[Decimal | None] = mapped_column(DecimalType(18, 4))

    employee: Mapped[Employee] = relationship(back_populates="components")


class PayrollRun(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Processamento salarial de um mês. draft → approved → closed; cancelável enquanto não fechado."""

    __tablename__ = "hr_payroll_runs"
    __table_args__ = (UniqueConstraint("company_id", "year", "month", name="uq_hr_payroll_runs_period"),)

    year: Mapped[int] = mapped_column(Integer, nullable=False)
    month: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    run_date: Mapped[date] = mapped_column(Date, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(300))
    total_gross: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    total_deductions: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    total_net: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    payslips: Mapped[list["Payslip"]] = relationship(
        back_populates="run", cascade="all, delete-orphan", lazy="selectin"
    )


class Payslip(IdMixin, Base):
    __tablename__ = "hr_payslips"

    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_payroll_runs.id", ondelete="CASCADE"), index=True)
    employee_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_employees.id"), nullable=False, index=True)
    employee_code: Mapped[str | None] = mapped_column(String(30))
    employee_name: Mapped[str | None] = mapped_column(String(200))
    base_salary: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    gross: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    deductions: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    net: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)

    run: Mapped[PayrollRun] = relationship(back_populates="payslips")
    lines: Mapped[list["PayslipLine"]] = relationship(
        back_populates="payslip", cascade="all, delete-orphan", lazy="selectin"
    )


class PayslipLine(IdMixin, Base):
    __tablename__ = "hr_payslip_lines"

    payslip_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_payslips.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(30), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)  # base | earning | deduction
    amount: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)

    payslip: Mapped[Payslip] = relationship(back_populates="lines")


# ---------------------------------------------------------------------------
# Contratos
# ---------------------------------------------------------------------------
class EmployeeContract(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Contrato de trabalho. O estado (agendado, activo, caducado, terminado) sai das datas, não se guarda."""

    __tablename__ = "hr_contracts"

    employee_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_employees.id"), nullable=False, index=True)
    contract_type: Mapped[str] = mapped_column(String(20), nullable=False)  # permanent|fixed_term|service
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date, index=True)
    trial_end_date: Mapped[date | None] = mapped_column(Date)
    position: Mapped[str | None] = mapped_column(String(100))
    department: Mapped[str | None] = mapped_column(String(100))
    base_salary: Mapped[Decimal] = mapped_column(DecimalType(18, 2), nullable=False)
    notes: Mapped[str | None] = mapped_column(String(500))
    previous_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("hr_contracts.id"))  # renovação ou alteração
    ended_on: Mapped[date | None] = mapped_column(Date)  # último dia, se terminou antes do previsto
    end_reason: Mapped[str | None] = mapped_column(String(300))


# ---------------------------------------------------------------------------
# Assiduidade, férias e ausências
# ---------------------------------------------------------------------------
class Holiday(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "hr_holidays"
    __table_args__ = (UniqueConstraint("company_id", "day", name="uq_hr_holidays_company_day"),)

    day: Mapped[date] = mapped_column(Date, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)


class LeaveRequest(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Férias ou ausência. pending → approved | rejected; anulável. `days` são dias de trabalho do colaborador."""

    __tablename__ = "hr_leaves"

    employee_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_employees.id"), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    days: Mapped[int] = mapped_column(Integer, nullable=False)
    paid: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    notes: Mapped[str | None] = mapped_column(String(300))
    decided_by: Mapped[str | None] = mapped_column(String(36))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_reason: Mapped[str | None] = mapped_column(String(300))


class VacationEntitlement(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Dias de férias de um ano concreto, quando diferem do habitual (ano de admissão, dias transitados...)."""

    __tablename__ = "hr_vacation_entitlements"
    __table_args__ = (UniqueConstraint("employee_id", "year", name="uq_hr_vacation_entitlements_year"),)

    employee_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_employees.id"), nullable=False)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    days: Mapped[int] = mapped_column(Integer, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(300))


class AttendanceRecord(IdMixin, TimestampMixin, CompanyMixin, Base):
    __tablename__ = "hr_attendance"
    __table_args__ = (UniqueConstraint("employee_id", "day", name="uq_hr_attendance_employee_day"),)

    employee_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_employees.id"), nullable=False)
    day: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    check_in: Mapped[time] = mapped_column(Time, nullable=False)
    check_out: Mapped[time] = mapped_column(Time, nullable=False)  # antes da entrada = saiu no dia seguinte
    break_minutes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    worked_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(300))


# ---------------------------------------------------------------------------
# Avaliação de desempenho e formação
# ---------------------------------------------------------------------------
class Appraisal(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Avaliação de desempenho num período. draft → closed; fechada já não se altera."""

    __tablename__ = "hr_appraisals"

    employee_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_employees.id"), nullable=False, index=True)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    reviewer: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    score: Mapped[Decimal] = mapped_column(DecimalType(7, 2), nullable=False)  # média ponderada, 0-100
    strengths: Mapped[str | None] = mapped_column(String(1000))
    improvements: Mapped[str | None] = mapped_column(String(1000))
    goals: Mapped[str | None] = mapped_column(String(1000))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    lines: Mapped[list["AppraisalLine"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="AppraisalLine.line_no")


class AppraisalLine(IdMixin, Base):
    __tablename__ = "hr_appraisal_lines"

    appraisal_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_appraisals.id", ondelete="CASCADE"), index=True)
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    criterion: Mapped[str] = mapped_column(String(200), nullable=False)
    weight: Mapped[Decimal] = mapped_column(DecimalType(7, 2), nullable=False)
    score: Mapped[Decimal] = mapped_column(DecimalType(7, 2), nullable=False)
    comment: Mapped[str | None] = mapped_column(String(500))


class Training(IdMixin, TimestampMixin, CompanyMixin, VersionMixin, Base):
    """Acção de formação. planned → completed | cancelled."""

    __tablename__ = "hr_trainings"

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(200))
    location: Mapped[str | None] = mapped_column(String(200))
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    hours: Mapped[Decimal] = mapped_column(DecimalType(7, 2), default=ZERO, nullable=False)
    cost: Mapped[Decimal] = mapped_column(DecimalType(18, 2), default=ZERO, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="planned", nullable=False)
    notes: Mapped[str | None] = mapped_column(String(500))

    participants: Mapped[list["TrainingParticipant"]] = relationship(cascade="all, delete-orphan", lazy="selectin")


class TrainingParticipant(IdMixin, Base):
    __tablename__ = "hr_training_participants"
    __table_args__ = (UniqueConstraint("training_id", "employee_id", name="uq_hr_training_participants"),)

    training_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_trainings.id", ondelete="CASCADE"))
    employee_id: Mapped[str] = mapped_column(String(36), ForeignKey("hr_employees.id"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), default="enrolled", nullable=False)  # enrolled|completed|missed
    score: Mapped[Decimal | None] = mapped_column(DecimalType(7, 2))
    certificate: Mapped[str | None] = mapped_column(String(100))
    valid_until: Mapped[date | None] = mapped_column(Date)
