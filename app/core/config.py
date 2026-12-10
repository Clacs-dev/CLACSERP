from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

DEFAULT_SECRET = "change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "CLACS ERP"
    # AMBIENTE: False = desenvolvimento, True = produção.
    # Em desenvolvimento a DATABASE_URL aceita SQLite ou PostgreSQL;
    # em produção exige PostgreSQL.
    ambiente: bool = False
    database_url: str = "sqlite:///./data/clacs_erp.db"
    secret_key: str = DEFAULT_SECRET
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 14
    cors_origins: str = "http://localhost:5173,http://localhost:3000"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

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
            raise RuntimeError(
                "Em produção (AMBIENTE=true) a DATABASE_URL tem de ser PostgreSQL, não SQLite."
            )
    return settings
