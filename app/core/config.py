import os
from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

DEFAULT_SECRET = "change-me"
DEFAULT_DATABASE_URL = "sqlite:///./data/clacs_erp.db"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "CLACS ERP"
    # AMBIENTE: False = desenvolvimento, True = produção.
    # Em desenvolvimento a DATABASE_URL aceita SQLite ou PostgreSQL;
    # em produção exige PostgreSQL.
    ambiente: bool = False
    database_url: str = DEFAULT_DATABASE_URL
    secret_key: str = DEFAULT_SECRET

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalize_database_url(cls, v: str) -> str:
        # Render/Heroku fornecem "postgres://..."; o SQLAlchemy 2.x só aceita
        # "postgresql://". Normaliza o esquema e tira espaços/aspas acidentais.
        if isinstance(v, str):
            v = v.strip().strip('"').strip("'")
            if v.startswith("postgres://"):
                v = "postgresql://" + v[len("postgres://"):]
        return v
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 14
    cors_origins: str = "http://localhost:5173,http://localhost:3000"

    # URL base do frontend (para os links de convite / reposição de senha).
    app_base_url: str = "http://localhost:5173"
    # URL base PÚBLICA deste backend (para os links de validação de documentos).
    # Vazio = usa app_base_url. Em produção definir para o domínio do backend.
    public_base_url: str = ""
    invite_token_expire_hours: int = 168  # 7 dias
    reset_token_expire_hours: int = 2

    # SMTP (envio de convites e reposições). Sem SMTP_HOST, o email não é enviado
    # e, em desenvolvimento, o token é devolvido na resposta para testes.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "CLACS ERP <no-reply@clacs.local>"
    smtp_tls: bool = True

    # --- Tarefas automáticas, cópias de segurança e monitorização ---
    # Corre dentro do próprio serviço (de minuto a minuto). Desligar se forem feitas por um cron com scripts.run_jobs.
    scheduler_enabled: bool = True
    # Pasta das cópias diárias. Tem de sobreviver aos reinícios (disco persistente); vazio = sem cópia automática.
    backup_dir: str = ""
    backup_keep: int = Field(default=14, ge=1)
    backup_hour: int = Field(default=2, ge=0, le=23)  # hora de Luanda
    # Quem recebe os avisos técnicos (erros do servidor, base em baixo, cópia falhada). Vazio = ninguém.
    monitor_email: str = ""
    # Protege GET /metrics (Prometheus). Vazio = o endereço não existe.
    metrics_token: str = ""

    # --- SAF-T (AO) / Facturação (Decreto Presidencial 312/2018; XSD AO_1.01_01) ---
    # Chave privada RSA (1024 bits) que assina os documentos. Em texto PEM (SAFT_PRIVATE_KEY)
    # ou caminho para um ficheiro .pem (SAFT_PRIVATE_KEY_PATH). Sem chave, os documentos
    # ficam com Hash="0" (ficheiro não assinado) e o SAF-T não é válido para a AGT.
    saft_private_key: str = ""
    saft_private_key_path: str = ""
    # Versão da chave usada no campo HashControl ("0" = programa não validado pela AGT).
    saft_key_version: str = "0"
    # Metadados do produtor de software para o Header do SAF-T.
    saft_software_validation_number: str = "0"  # nº de certificação AGT (padrão \d+/AGT/\d{4}); "0" = não validado
    saft_product_id: str = "CLACS ERP/CLACS"     # formato "nome do produto/produtor"
    saft_product_version: str = "1.0"
    saft_tax_entity: str = "Global"              # estabelecimento/entidade a que respeita o ficheiro
    saft_product_company_tax_id: str = "999999999"  # NIF do produtor do software

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_host)

    @property
    def is_production(self) -> bool:
        return self.ambiente

    @property
    def environment(self) -> str:
        return "production" if self.ambiente else "development"

    @property
    def database_backend(self) -> str:
        return make_url(self.database_url).get_backend_name()


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    if settings.is_production:
        if settings.secret_key == DEFAULT_SECRET:
            raise RuntimeError("SECRET_KEY tem de ser definida em produção (AMBIENTE=true).")
        if settings.database_backend == "sqlite":
            if not os.getenv("DATABASE_URL"):
                raise RuntimeError(
                    "Em produção (AMBIENTE=true) falta definir a variável de ambiente "
                    "DATABASE_URL (PostgreSQL) no serviço. Está a usar o valor por omissão (SQLite)."
                )
            raise RuntimeError(
                "Em produção (AMBIENTE=true) a DATABASE_URL tem de ser PostgreSQL, não SQLite. "
                f"Valor lido não é PostgreSQL (backend='{settings.database_backend}')."
            )
    return settings
