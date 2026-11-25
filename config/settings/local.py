# ruff: noqa: F403, F405
"""Local development settings for Zamirzac Solutions ERP."""

import socket
from .base import *

DEBUG = env_bool("DJANGO_DEBUG", "DEBUG", default=True)

_environment = env_str("ENVIRONMENT", default=ENVIRONMENT).lower()
_secret_key = env_str("DJANGO_SECRET_KEY", "SECRET_KEY", default=SECRET_KEY)
_is_non_dev = _environment != "development"


def _is_pg_available(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=0.3):
            return True
    except OSError:
        return False


db_config = build_database_config(
    require_postgres=_is_non_dev,
    allow_sqlite_fallback=not _is_non_dev,
)

# In local development only, fall back to SQLite when local PostgreSQL is not running.
if (
    not _is_non_dev
    and db_config.get("ENGINE") == "django.db.backends.postgresql"
    and db_config.get("HOST") in ("localhost", "127.0.0.1", "::1", "")
    and not _is_pg_available(
        str(db_config.get("HOST") or "localhost"),
        int(db_config.get("PORT") or 5432),
    )
):
    db_config = {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": resolve_sqlite_name(),
        "ATOMIC_REQUESTS": False,
        "CONN_MAX_AGE": 0,
    }

DATABASES = {"default": db_config}

validate_production_guardrails(_environment, _secret_key, DEBUG, DATABASES["default"])
