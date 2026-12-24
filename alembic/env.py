from logging.config import fileConfig

from alembic import context

import app.models  # noqa: F401  (regista todas as tabelas)
from app.core.config import get_settings
from app.core.database import engine
from app.models import Base
from app.models.base import DecimalType

config = context.config
# `engine` nos atributos: outra base que não a da aplicação (testar a reposição de uma cópia).
engine = config.attributes.get("engine", engine)
if config.config_file_name is not None and "engine" not in config.attributes:
    # As migrações correm no arranque do serviço: sem isto, calavam os registos da aplicação dali em diante.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def render_item(type_, obj, autogen_context):
    # DecimalType é TEXT no SQLite e NUMERIC no PostgreSQL: as migrações usam o próprio tipo.
    if type_ == "type" and isinstance(obj, DecimalType):
        autogen_context.imports.add("from app.models.base import DecimalType")
        return f"DecimalType({obj.precision}, {obj.scale})"
    return False


def run_migrations_offline() -> None:
    context.configure(
        url=get_settings().database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
        render_item=render_item,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    with engine.connect() as connection:
        if connection.dialect.name == "sqlite":
            # A recriação de tabelas em batch (ALTER TABLE que o SQLite não suporta) precisa das FKs
            # desligadas; aplicado na ligação DBAPI, fora de qualquer transacção. Em produção é
            # PostgreSQL e este ramo não corre.
            connection.connection.dbapi_connection.execute("PRAGMA foreign_keys=OFF")
        # render_as_batch: o SQLite não suporta ALTER TABLE completo.
        context.configure(
            connection=connection, target_metadata=target_metadata, render_as_batch=True, render_item=render_item
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
