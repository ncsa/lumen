"""Run the Alembic migrations that ship with the package."""

from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig

# alembic.ini and migrations/ live inside the package so they ship in the wheel.
ALEMBIC_INI = Path(__file__).resolve().parent / "alembic.ini"


def alembic_config(database_url: str, *, configure_logging: bool = True) -> AlembicConfig:
    cfg = AlembicConfig(str(ALEMBIC_INI))
    # ConfigParser treats % as interpolation; URL-encoded passwords contain it.
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    # False keeps the caller's logging: alembic.ini would set the root logger to WARNING.
    cfg.attributes["configure_logging"] = configure_logging
    return cfg


def upgrade(database_url: str, revision: str = "head", *, configure_logging: bool = True) -> None:
    command.upgrade(alembic_config(database_url, configure_logging=configure_logging), revision)


def downgrade(database_url: str, revision: str) -> None:
    command.downgrade(alembic_config(database_url), revision)
