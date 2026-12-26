from __future__ import annotations

from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, event, make_url, pool

from discovery.config import Settings
from discovery.database import models  # noqa: F401  (register ORM models on Base.metadata)
from discovery.database.base import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _get_database_url() -> str:
    x_arguments = context.get_x_argument(as_dictionary=True)
    if x_arguments.get("db_url"):
        return str(x_arguments["db_url"])

    configured = config.get_main_option("sqlalchemy.url")
    if configured and configured.strip():
        return configured.strip()

    # Settings does not require a YouTube API key, so migrations work offline.
    return Settings().database_url.render_as_string(hide_password=False)


def _ensure_database_directory(database_url: str) -> None:
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        return
    database = url.database
    if database and database != ":memory:":
        Path(database).expanduser().parent.mkdir(parents=True, exist_ok=True)


def run_migrations_offline() -> None:
    database_url = _get_database_url()
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    database_url = _get_database_url()
    _ensure_database_directory(database_url)
    connectable = create_engine(
        database_url,
        poolclass=pool.NullPool,
        connect_args={"isolation_level": None},
    )

    # pysqlite's legacy transaction handling implicitly commits before DDL.
    # Switch the migration connection to explicit BEGIN/COMMIT so a failed data
    # migration rolls back table rebuilds and never leaves a half-migrated DB.
    @event.listens_for(connectable, "connect")
    def _enable_explicit_transactions(dbapi_connection, _connection_record) -> None:
        dbapi_connection.isolation_level = None

    @event.listens_for(connectable, "begin")
    def _emit_begin(connection) -> None:
        connection.exec_driver_sql("BEGIN")

    try:
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                render_as_batch=True,
                compare_type=True,
                transactional_ddl=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
