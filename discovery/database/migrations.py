from __future__ import annotations

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import URL, inspect, make_url, text
from sqlalchemy.engine import Engine

from discovery.config import PROJECT_ROOT

ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"
ALEMBIC_SCRIPTS = PROJECT_ROOT / "alembic"


def _url_to_string(database_url: URL | str) -> str:
    url = make_url(database_url)
    return url.render_as_string(hide_password=False)


def make_alembic_config(database_url: URL | str | None = None) -> Config:
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("script_location", str(ALEMBIC_SCRIPTS))
    if database_url is not None:
        escaped_url = _url_to_string(database_url).replace("%", "%%")
        config.set_main_option("sqlalchemy.url", escaped_url)
    return config


def upgrade_database(database_url: URL | str, revision: str = "head") -> None:
    command.upgrade(make_alembic_config(database_url), revision)


def downgrade_database(database_url: URL | str, revision: str) -> None:
    command.downgrade(make_alembic_config(database_url), revision)


def get_head_revision() -> str | None:
    scripts = ScriptDirectory.from_config(make_alembic_config())
    return scripts.get_current_head()


def get_schema_version(engine: Engine) -> str | None:
    """Return the Alembic revision number stored in the database, if present."""

    inspector = inspect(engine)
    if "alembic_version" not in inspector.get_table_names():
        return None
    with engine.connect() as connection:
        value = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one_or_none()
        return str(value) if value is not None else None
