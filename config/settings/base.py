"""
Base settings for Zamirzac Solutions ERP.
Shared across all environments (local, testing, production).
"""

import os
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Load environment variables from .env if present
load_dotenv(BASE_DIR / ".env")


def env_str(*names: str, default: str = "") -> str:
    """Return the first non-empty environment variable value among names."""
    for name in names:
        raw = os.getenv(name)
        if raw is not None and raw.strip():
            return raw.strip()
    return default


def env_bool(*names: str, default: bool = False) -> bool:
    """Parse a boolean environment variable safely across one or more key names."""
    for name in names:
        raw = os.getenv(name)
        if raw is not None and raw.strip():
            return raw.strip().lower() in ("true", "1", "yes")
    return default


def resolve_dir(env_name: str, default_subdir: str) -> Path:
    """Resolve a directory setting from an environment variable or BASE_DIR."""
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return BASE_DIR / default_subdir
    path = Path(raw)
    return path if path.is_absolute() else BASE_DIR / path


def is_running_tests() -> bool:
    """Return True when executing under pytest or Django's test runner."""
    settings_mod = os.getenv("DJANGO_SETTINGS_MODULE", "")
    return (
        "pytest" in sys.modules
        or "test" in sys.argv
        or settings_mod.endswith(".testing")
    )


def parse_database_url(database_url: str) -> dict[str, Any]:
    """
    Parse DATABASE_URL into a Django DATABASES['default'] dictionary.
    Supports postgresql://, postgres://, and sqlite:// URLs without external dependencies.
    """
    parsed = urlparse(database_url.strip())
    scheme = (parsed.scheme or "").lower()

    if scheme in ("postgres", "postgresql"):
        query_params = parse_qs(parsed.query)
        options = {key: values[-1] for key, values in query_params.items() if values}
        config: dict[str, Any] = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": unquote(parsed.path.lstrip("/")),
            "USER": unquote(parsed.username or ""),
            "PASSWORD": unquote(parsed.password or ""),
            "HOST": parsed.hostname or "",
            "PORT": str(parsed.port or 5432),
        }
        if options:
            config["OPTIONS"] = options
        return config

    if scheme == "sqlite":
        db_path = unquote(parsed.path or "")
        if db_path.startswith("/") and len(db_path) > 2 and db_path[2] == ":":
            # Strip leading slash on Windows paths like /D:/path/db.sqlite3
            db_path = db_path[1:]
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": db_path or str(BASE_DIR / "db.sqlite3"),
        }

    raise ValueError(f"Unsupported DATABASE_URL scheme: '{scheme}'.")


def build_postgres_options(extra_options: dict | None = None) -> dict:
    """Build PostgreSQL connection OPTIONS from environment variables."""
    options: dict = {}

    connect_timeout = int(os.getenv("DB_CONNECT_TIMEOUT", "10"))
    if connect_timeout > 0:
        options["connect_timeout"] = connect_timeout

    sslmode = os.getenv("DB_SSLMODE", "prefer").strip()
    if sslmode:
        options["sslmode"] = sslmode

    statement_timeout_ms = int(os.getenv("DB_STATEMENT_TIMEOUT_MS", "30000"))
    if statement_timeout_ms > 0:
        options["options"] = f"-c statement_timeout={statement_timeout_ms}"

    if extra_options:
        merged = {**options, **extra_options}
        if "options" in options and "options" in extra_options:
            merged["options"] = f"{options['options']} {extra_options['options']}".strip()
        return merged
    return options


def _path_is_absolute(raw: str, path: Path) -> bool:
    """True for POSIX absolutes and Windows drive paths (D:/...) on any OS."""
    if path.is_absolute():
        return True
    return len(raw) >= 3 and raw[1] == ":" and raw[0].isalpha()


def resolve_sqlite_name(default_name: Path | str | None = None) -> Path | str:
    """Resolve the SQLite database file path or ':memory:' target."""
    sqlite_path = os.getenv("SQLITE_DATABASE_PATH", "").strip()
    if sqlite_path:
        if sqlite_path == ":memory:":
            return sqlite_path
        path = Path(sqlite_path)
        return path if _path_is_absolute(sqlite_path, path) else BASE_DIR / path

    db_name = os.getenv("DB_NAME", "").strip()
    if db_name == ":memory:":
        return db_name
    if db_name and (db_name.endswith(".sqlite3") or db_name.endswith(".db")):
        path = Path(db_name)
        return path if path.is_absolute() else BASE_DIR / path

    return default_name if default_name is not None else BASE_DIR / "db.sqlite3"


def build_database_config(
    *, require_postgres: bool = False, allow_sqlite_fallback: bool = True
) -> dict:
    """
    Build DATABASES['default'] from DB_* environment variables with DATABASE_URL fallback.
    Applies CONN_MAX_AGE, CONN_HEALTH_CHECKS, ATOMIC_REQUESTS=False, and PostgreSQL timeouts/sslmode.
    """
    db_engine = os.getenv("DB_ENGINE", "").strip().lower()
    database_url = os.getenv("DATABASE_URL", "").strip()
    db_name = os.getenv("DB_NAME", "").strip()
    db_user = os.getenv("DB_USER", "").strip()
    db_password = os.getenv("DB_PASSWORD", "").strip()
    db_host = os.getenv("DB_HOST", "").strip()
    db_port = os.getenv("DB_PORT", "5432").strip() or "5432"

    default_conn_age = "600" if require_postgres else "60"
    conn_max_age = int(os.getenv("DB_CONN_MAX_AGE", default_conn_age))
    conn_health_checks = env_bool("DB_CONN_HEALTH_CHECKS", default=True)
    use_sqlite = env_bool("USE_SQLITE", default=False)
    use_sqlite_for_tests = env_bool("USE_SQLITE_FOR_TESTS", default=False)

    sqlite_engines = {"sqlite", "sqlite3", "django.db.backends.sqlite3"}
    pg_engines = {"postgresql", "postgres", "django.db.backends.postgresql"}

    # Allow local test runs to use SQLite when USE_SQLITE_FOR_TESTS=True and Postgres isn't required.
    if not require_postgres and is_running_tests() and use_sqlite_for_tests:
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": resolve_sqlite_name(default_name=":memory:"),
            "ATOMIC_REQUESTS": False,
        }

    # Primary: build PostgreSQL configuration from DB_* env vars.
    # A leftover local USE_SQLITE / sqlite DB_ENGINE must not override a complete Postgres config.
    has_pg_vars = bool(db_name and db_user and db_password and db_host)
    sqlite_requested = use_sqlite or db_engine in sqlite_engines
    if has_pg_vars and (require_postgres or not db_engine or db_engine in pg_engines):
        return {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": db_name,
            "USER": db_user,
            "PASSWORD": db_password,
            "HOST": db_host,
            "PORT": db_port,
            "ATOMIC_REQUESTS": False,
            "CONN_MAX_AGE": conn_max_age,
            "CONN_HEALTH_CHECKS": conn_health_checks,
            "OPTIONS": build_postgres_options(),
        }

    # Reject explicit SQLite when PostgreSQL is mandatory and neither DB_* nor a Postgres URL is set.
    pg_url = database_url.startswith("postgres://") or database_url.startswith("postgresql://")
    if require_postgres and sqlite_requested and not pg_url:
        raise ImproperlyConfigured(
            "SQLite is forbidden when PostgreSQL is required (ENVIRONMENT != 'development')."
        )

    # Explicit SQLite in local development.
    if not require_postgres and sqlite_requested:
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": resolve_sqlite_name(),
            "ATOMIC_REQUESTS": False,
            "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "0")),
        }

    # Fallback: parse DATABASE_URL.
    if database_url:
        try:
            db_conf = parse_database_url(database_url)
        except ValueError as exc:
            raise ImproperlyConfigured(str(exc)) from exc

        if db_conf.get("ENGINE") == "django.db.backends.postgresql":
            if not (db_conf.get("NAME") and db_conf.get("USER") and db_conf.get("HOST")):
                raise ImproperlyConfigured(
                    "DATABASE_URL must include host, user, and database name."
                )
            return {
                **db_conf,
                "ATOMIC_REQUESTS": False,
                "CONN_MAX_AGE": conn_max_age,
                "CONN_HEALTH_CHECKS": conn_health_checks,
                "OPTIONS": build_postgres_options(db_conf.get("OPTIONS")),
            }

        if require_postgres:
            raise ImproperlyConfigured(
                "Production DATABASE_URL must use a PostgreSQL scheme (postgresql:// or postgres://)."
            )
        return {
            **db_conf,
            "ATOMIC_REQUESTS": False,
            "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "0")),
        }

    if require_postgres:
        raise ImproperlyConfigured(
            "Production database requires DB_NAME, DB_USER, DB_PASSWORD, and DB_HOST (or DATABASE_URL)."
        )

    if allow_sqlite_fallback:
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": resolve_sqlite_name(),
            "ATOMIC_REQUESTS": False,
            "CONN_MAX_AGE": 0,
        }

    raise ImproperlyConfigured("Database configuration is incomplete.")


def build_cache_config(
    redis_url: str | None = None, *, force_locmem: bool | None = None
) -> dict:
    """Configure RedisCache when REDIS_URL is set outside test runs, else LocMemCache."""
    url = (os.getenv("REDIS_URL", "") if redis_url is None else redis_url).strip()
    use_locmem = is_running_tests() if force_locmem is None else force_locmem
    if url and not use_locmem:
        return {
            "default": {
                "BACKEND": "django.core.cache.backends.redis.RedisCache",
                "LOCATION": url,
            }
        }
    return {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "zamirzac-erp-local",
        }
    }


def validate_production_guardrails(
    environment: str, secret_key: str, debug: bool, db_config: dict
) -> None:
    """Enforce production security guardrails whenever ENVIRONMENT != 'development'."""
    if environment == "development":
        return

    if debug:
        raise ImproperlyConfigured(
            "DEBUG=True is forbidden when ENVIRONMENT is not 'development'."
        )

    secret_lower = (secret_key or "").strip().lower()
    blocked_markers = (
        "django-insecure-",
        "insecure",
        "dev",
        "change-this",
        "change-me",
        "replace-with",
    )
    if not secret_lower or any(marker in secret_lower for marker in blocked_markers):
        raise ImproperlyConfigured(
            "SECRET_KEY / DJANGO_SECRET_KEY must be set to a strong non-placeholder value when ENVIRONMENT is not 'development'."
        )

    engine = str(db_config.get("ENGINE", "")).lower()
    if "sqlite" in engine or engine != "django.db.backends.postgresql":
        raise ImproperlyConfigured(
            "PostgreSQL is mandatory when ENVIRONMENT is not 'development'; SQLite is blocked."
        )


ENVIRONMENT = env_str("ENVIRONMENT", default="development").lower()

SECRET_KEY = env_str(
    "DJANGO_SECRET_KEY",
    "SECRET_KEY",
    default="insecure-dev-secret-key-change-in-production",
)

DEBUG = env_bool("DJANGO_DEBUG", "DEBUG", default=False)

ALLOWED_HOSTS = [
    h.strip()
    for h in env_str(
        "DJANGO_ALLOWED_HOSTS", "ALLOWED_HOSTS", default="localhost,127.0.0.1"
    ).split(",")
    if h.strip()
]

# Application definition
DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

THIRD_PARTY_APPS = [
    "rest_framework",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
]

LOCAL_APPS = [
    "apps.common",
    "apps.core",
    "apps.parties",
    "apps.catalog",
    "apps.purchases",
    "apps.sales",
    "apps.manufacturing",
    "apps.finance",
    "apps.hr",
    "apps.communication",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# Custom User Model
AUTH_USER_MODEL = "core.User"

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 8},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Internationalization
LANGUAGE_CODE = "en-us"
TIME_ZONE = env_str("DJANGO_TIME_ZONE", "TIME_ZONE", default="Asia/Kolkata")
USE_I18N = True
USE_TZ = True

# Static, Media & Private Media Files (WhiteNoise + env-configurable roots)
STATIC_URL = "/static/"
STATIC_ROOT = resolve_dir("STATIC_ROOT", "staticfiles")

MEDIA_URL = "/media/"
MEDIA_ROOT = resolve_dir("MEDIA_ROOT", "media")

PRIVATE_MEDIA_ROOT = resolve_dir("PRIVATE_MEDIA_ROOT", "private_media")

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# Caching (Redis when REDIS_URL is configured; LocMemCache fallback for tests or single-node hosts)
REDIS_URL = os.getenv("REDIS_URL", "").strip()
CACHES = build_cache_config(REDIS_URL)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
SECURE_CONTENT_TYPE_NOSNIFF = True

# Django REST Framework Configuration
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_PAGINATION_CLASS": "apps.common.pagination.StandardResultsSetPagination",
    "PAGE_SIZE": 25,
    "EXCEPTION_HANDLER": "apps.common.exceptions.custom_exception_handler",
    "DEFAULT_THROTTLE_RATES": {
        "auth": "10/min",
    },
}

# SimpleJWT Configuration
JWT_ACCESS_MINUTES = int(
    os.getenv("JWT_ACCESS_MINUTES")
    or os.getenv("JWT_ACCESS_TOKEN_LIFETIME_MINUTES", "60")
)
JWT_REFRESH_DAYS = int(
    os.getenv("JWT_REFRESH_DAYS")
    or os.getenv("JWT_REFRESH_TOKEN_LIFETIME_DAYS", "7")
)
MAGIC_LINK_EXPIRY_MINUTES = int(os.getenv("MAGIC_LINK_EXPIRY_MINUTES", "15"))

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=JWT_ACCESS_MINUTES),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=JWT_REFRESH_DAYS),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "ALGORITHM": "HS256",
    "SIGNING_KEY": SECRET_KEY,
    "AUTH_HEADER_TYPES": ("Bearer",),
    "AUTH_HEADER_NAME": "HTTP_AUTHORIZATION",
    "USER_ID_FIELD": "id",
    "USER_ID_CLAIM": "user_id",
}

# Frontend & CORS Configuration
# Base URL for every link in outgoing emails
FRONTEND_URL = (os.getenv("FRONTEND_URL", "").strip() or "http://localhost:5173").rstrip("/")
CORS_ALLOW_CREDENTIALS = env_bool("CORS_ALLOW_CREDENTIALS", default=True)
CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ALLOWED_ORIGINS",
        "http://localhost:8080,http://127.0.0.1:8080,http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000,http://127.0.0.1:3000",
    ).split(",")
    if origin.strip()
]
CORS_ALLOWED_ORIGIN_REGEXES = [
    r"^http://localhost:\d+$",
    r"^http://127\.0\.0\.1:\d+$",
]

CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "CSRF_TRUSTED_ORIGINS",
        "http://localhost:8080,http://127.0.0.1:8080,http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000,http://127.0.0.1:3000",
    ).split(",")
    if origin.strip()
]

# Email Configuration
EMAIL_BACKEND = os.getenv(
    "EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend"
)
EMAIL_HOST = os.getenv("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", default=True)
EMAIL_USE_SSL = env_bool("EMAIL_USE_SSL", default=False)
EMAIL_TIMEOUT = int(os.getenv("EMAIL_TIMEOUT", "30"))
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.getenv(
    "DEFAULT_FROM_EMAIL", EMAIL_HOST_USER or "no-reply@zamirzac.com"
)
def resolve_test_email_recipient(
    environment: str | None = None,
    raw_recipient: str | None = None,
) -> str | None:
    """
    Fail-closed resolver for TEST_EMAIL_RECIPIENT.
    A missing, blank, or non-'development' ENVIRONMENT is treated as production (returns None).
    """
    env_name = (
        os.getenv("ENVIRONMENT", "") if environment is None else environment
    ).strip().lower()
    recipient = (
        os.getenv("TEST_EMAIL_RECIPIENT", "") if raw_recipient is None else raw_recipient
    ).strip()
    if env_name != "development" or not recipient:
        return None
    return recipient


TEST_EMAIL_RECIPIENT = resolve_test_email_recipient()

# Celery & Redis Configuration
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0")
CELERY_RESULT_BACKEND = os.getenv(
    "CELERY_RESULT_BACKEND", "redis://127.0.0.1:6379/1"
)
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_TASK_ACKS_LATE = env_bool("CELERY_TASK_ACKS_LATE", default=True)
CELERY_TASK_REJECT_ON_WORKER_LOST = env_bool(
    "CELERY_TASK_REJECT_ON_WORKER_LOST", default=True
)
CELERY_WORKER_PREFETCH_MULTIPLIER = int(
    os.getenv("CELERY_WORKER_PREFETCH_MULTIPLIER", "1")
)
CELERY_TASK_SOFT_TIME_LIMIT = int(os.getenv("CELERY_TASK_SOFT_TIME_LIMIT", "300"))
CELERY_TASK_TIME_LIMIT = int(os.getenv("CELERY_TASK_TIME_LIMIT", "600"))
# Dev mode: run tasks synchronously without Redis (set CELERY_TASK_ALWAYS_EAGER=True in .env)
CELERY_TASK_ALWAYS_EAGER = env_bool("CELERY_TASK_ALWAYS_EAGER", default=False)
CELERY_TASK_EAGER_PROPAGATES = CELERY_TASK_ALWAYS_EAGER
from celery.schedules import crontab  # noqa: E402

CELERY_BEAT_SCHEDULE = {
    "dispatch-daily-overdue-payment-reminders": {
        "task": "apps.sales.tasks.dispatch_overdue_payment_reminders",
        "schedule": 86400.0,  # Evaluates and dispatches daily respecting frequency gap
    },
    "dispatch-monthly-gstr-returns": {
        "task": "apps.sales.tasks.dispatch_monthly_gstr_return_task",
        "schedule": 86400.0,  # Evaluates daily, dispatches on configured monthly filing day
    },
    "dispatch-weekly-inventory-stock-alerts": {
        "task": "apps.catalog.tasks.dispatch_inventory_stock_alerts_task",
        "schedule": 86400.0 * 7,  # Evaluates weekly for low stock and 6-month dead stock
    },
    "dispatch-daily-crm-meeting-reminders": {
        "task": "apps.communication.tasks.dispatch_crm_meeting_reminders",
        "schedule": 86400.0,
    },
    "send-whatsapp-payment-reminders": {
        "task": "apps.communication.tasks.dispatch_overdue_reminders_whatsapp",
        "schedule": crontab(hour=10, minute=30),  # office hours, never at night
    },
    "sync-whatsapp-templates": {
        "task": "apps.communication.tasks.sync_whatsapp_templates",
        "schedule": crontab(hour=10, minute=0),  # before the reminders
    },
    "cleanup-old-audit-and-log-records": {
        "task": "apps.communication.tasks.cleanup_old_audit_and_log_records",
        "schedule": 86400.0 * 7,
    },
}

# SSL support for cloud Redis providers (rediss://)
# Enforce strict TLS certificate verification (CERT_REQUIRED) to prevent server impersonation.
if CELERY_BROKER_URL.startswith("rediss://"):
    import ssl

    ssl_options: dict[str, Any] = {
        "ssl_cert_reqs": ssl.CERT_REQUIRED,
    }
    ca_certs = os.getenv("REDIS_SSL_CA_CERTS")
    if ca_certs:
        ssl_options["ssl_ca_certs"] = ca_certs

    CELERY_BROKER_USE_SSL = ssl_options
    CELERY_REDIS_BACKEND_USE_SSL = ssl_options

# WhatsApp Business (Meta Cloud API). Credentials are WHATSAPP_API_TOKEN etc. in .env.
WHATSAPP_GRAPH_VERSION = env_str("WHATSAPP_GRAPH_VERSION", default="v25.0")
WHATSAPP_BUSINESS_NAME = env_str("WHATSAPP_BUSINESS_NAME", default="")  # default: company name
WHATSAPP_DAILY_LIMIT = int(env_str("WHATSAPP_DAILY_LIMIT", default="80"))  # new numbers may reach 250 people a day
# Pretend to send when not connected (development only; otherwise messages would look sent)
WHATSAPP_SIMULATE = env_bool("WHATSAPP_SIMULATE", default=False)
# ERPs that share this number: Meta calls one webhook, which passes the event on to these addresses
WHATSAPP_WEBHOOK_FORWARD_URLS = [
    u.strip() for u in env_str("WHATSAPP_WEBHOOK_FORWARD_URLS", default="").split(",") if u.strip()
]

# Set to False for a business without a GST registration: no GST on sales, no tax invoices,
# and GST paid on purchases is booked as cost.
GST_REGISTERED = env_bool("GST_REGISTERED", default=True)

# Optional External Indian GSTIN Taxpayer Lookup API (leave empty to use offline decoder only)
GST_LOOKUP_API_URL = os.getenv("GST_LOOKUP_API_URL", "").strip()
GST_LOOKUP_API_KEY = os.getenv("GST_LOOKUP_API_KEY", "").strip()

# Dynamic Company Branding Overrides from .env (supports URL or relative path for logo)
COMPANY_NAME = env_str("COMPANY_NAME", default="")
COMPANY_LOGO_URL = env_str("COMPANY_LOGO_URL", default="")





