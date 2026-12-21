"""Modelos de Recursos Humanos (doc. mestre §10, Fase 7 — módulo de evolução).

Baseline técnica: colaboradores, componentes salariais configuráveis (abonos/descontos, valor fixo ou
percentagem do salário base) e processamento mensal que gera os recibos. As regras legais de retenções e
contribuições (INSS, IRT, etc.) são CONFIGURADAS como componentes e TÊM DE SER VALIDADAS com a legislação
laboral e fiscal angolana. Integração com Contabilidade/Tesouraria e assiduidade ficam para a Fase 7b.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Integer, String, UniqueConstraint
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
