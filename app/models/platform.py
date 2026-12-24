"""Plataforma: autenticação em dois passos, alertas por email, relatórios guardados e cópias de segurança."""

from datetime import date, datetime

from sqlalchemy import JSON, BigInteger, Boolean, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CompanyMixin, IdMixin, TimestampMixin, utcnow


class UserTwoFactor(IdMixin, TimestampMixin, Base):
    """Segundo passo de um utilizador. Só conta depois de confirmado com um código da aplicação."""

    __tablename__ = "user_two_factor"

    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    secret: Mapped[str] = mapped_column(String(255), nullable=False)  # cifrado com a SECRET_KEY
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Último intervalo de 30 s aceite: o mesmo código não serve duas vezes.
    last_step: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserRecoveryCode(IdMixin, Base):
    """Código de recuperação, de uso único. Guarda-se só o resumo."""

    __tablename__ = "user_recovery_codes"
    __table_args__ = (UniqueConstraint("user_id", "code_hash"),)

    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AlertRule(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Um email periódico com os alertas escolhidos, para os destinatários escolhidos."""

    __tablename__ = "alert_rules"
    __table_args__ = (UniqueConstraint("company_id", "name"),)

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    types: Mapped[list] = mapped_column(JSON(none_as_null=True), nullable=False)
    recipients: Mapped[list] = mapped_column(JSON(none_as_null=True), nullable=False)
    frequency: Mapped[str] = mapped_column(String(10), nullable=False)  # daily | weekly
    weekday: Mapped[int] = mapped_column(Integer, default=1, nullable=False)  # 1 = segunda; só conta em weekly
    hour: Mapped[int] = mapped_column(Integer, default=7, nullable=False)  # hora de Luanda
    days_ahead: Mapped[int] = mapped_column(Integer, default=30, nullable=False)  # antecedência de contratos e certificados
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    # Só enquanto se repete um envio falhado: quem ainda não recebeu.
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    pending_recipients: Mapped[list | None] = mapped_column(JSON(none_as_null=True))


class AlertRun(IdMixin, CompanyMixin, Base):
    """Registo de cada envio (ou tentativa)."""

    __tablename__ = "alert_runs"

    rule_id: Mapped[str] = mapped_column(String(36), ForeignKey("alert_rules.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    trigger: Mapped[str] = mapped_column(String(10), nullable=False)  # auto | manual
    status: Mapped[str] = mapped_column(String(10), nullable=False)  # sent | partial | failed | empty
    counts: Mapped[dict] = mapped_column(JSON(none_as_null=True), nullable=False)
    sent_to: Mapped[list] = mapped_column(JSON(none_as_null=True), nullable=False)
    error: Mapped[str | None] = mapped_column(String(500))


class ReportDefinition(IdMixin, TimestampMixin, CompanyMixin, Base):
    """Relatório guardado: que dados, que colunas, que filtros, como agrupar. O resultado calcula-se na hora."""

    __tablename__ = "report_definitions"
    __table_args__ = (UniqueConstraint("company_id", "owner_id", "name"),)

    owner_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(String(300))
    dataset: Mapped[str] = mapped_column(String(40), nullable=False)
    definition: Mapped[dict] = mapped_column(JSON(none_as_null=True), nullable=False)
    shared: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class BackupRun(IdMixin, Base):
    """Cópia de segurança de toda a base (não é por empresa) e o resultado do teste de reposição."""

    __tablename__ = "backup_runs"

    # Uma cópia automática por dia, mesmo com várias instâncias do serviço. Vazio nas manuais.
    auto_day: Mapped[date | None] = mapped_column(Date, unique=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(10), nullable=False)  # running | ok | failed
    filename: Mapped[str | None] = mapped_column(String(200))
    size: Mapped[int | None] = mapped_column(BigInteger)
    rows: Mapped[int | None] = mapped_column(Integer)
    verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    error: Mapped[str | None] = mapped_column(String(500))
