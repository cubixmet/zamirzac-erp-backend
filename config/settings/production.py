# ruff: noqa: F403, F405
"""
Production settings for Zamirzac Solutions ERP.
Strictly hardened for production deployment in accordance with AI_DEVELOPMENT_RULES.md.
"""

import os
from urllib.parse import urlparse

from django.core.exceptions import ImproperlyConfigured
from .base import *

# 1. Debug Mode
DEBUG = False

# 2. Secret Key Validation
SECRET_KEY = env_str("DJANGO_SECRET_KEY", "SECRET_KEY")
TEST_EMAIL_RECIPIENT = None

# 3. Allowed Hosts Validation
hosts = env_str("DJANGO_ALLOWED_HOSTS", "ALLOWED_HOSTS").split(",")
ALLOWED_HOSTS = [h.strip() for h in hosts if h.strip()]
if not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:
    raise ImproperlyConfigured(
        "DJANGO_ALLOWED_HOSTS must contain explicit production hostnames and cannot be empty or contain wildcard '*'."
    )

# 4. Production Database Configuration (PostgreSQL Mandatory)
DATABASES = {
    "default": build_database_config(
        require_postgres=True,
        allow_sqlite_fallback=False,
    )
}

# Local .env often disables health checks for SQLite. Production Postgres always checks.
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True

validate_production_guardrails("production", SECRET_KEY, DEBUG, DATABASES["default"])

# 5. HTTPS, Cookies & Security Headers
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = os.getenv("SECURE_SSL_REDIRECT", "True").lower() in ("true", "1")

SESSION_COOKIE_SECURE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"

CSRF_COOKIE_SECURE = True
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = "Lax"

SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"

# HSTS Configuration (configurable via env for staging/prod rollout)
SECURE_HSTS_SECONDS = int(os.getenv("SECURE_HSTS_SECONDS", "31536000"))
SECURE_HSTS_INCLUDE_SUBDOMAINS = os.getenv("SECURE_HSTS_INCLUDE_SUBDOMAINS", "False").lower() in ("true", "1")
SECURE_HSTS_PRELOAD = os.getenv("SECURE_HSTS_PRELOAD", "False").lower() in ("true", "1")

# 6. CORS & CSRF Hardening
cors_origins = [o.strip() for o in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()]
if not cors_origins or any("*" in o for o in cors_origins):
    raise ImproperlyConfigured(
        "CORS_ALLOWED_ORIGINS must be explicitly configured with exact origins and cannot contain wildcards in production."
    )
CORS_ALLOWED_ORIGINS = cors_origins
CORS_ALLOWED_ORIGIN_REGEXES = []  # Disallow regex origins in production

csrf_origins = [o.strip() for o in os.getenv("CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()]
if not csrf_origins or any("*" in o for o in csrf_origins):
    raise ImproperlyConfigured(
        "CSRF_TRUSTED_ORIGINS must be explicitly configured with exact origins in production."
    )
CSRF_TRUSTED_ORIGINS = csrf_origins

# Links in outgoing emails must never point at a developer machine
FRONTEND_URL = os.getenv("FRONTEND_URL", "").strip().rstrip("/")
_frontend = urlparse(FRONTEND_URL)
if _frontend.scheme != "https" or _frontend.hostname in (None, "localhost", "127.0.0.1", "::1"):
    raise ImproperlyConfigured("FRONTEND_URL must be the public https:// address of the ERP in production.")

# 7. WhatsApp Webhook Security in Production
_wa_enabled = bool(
    os.getenv("WHATSAPP_API_TOKEN", "").strip()
    or os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
)
if _wa_enabled and not os.getenv("WHATSAPP_APP_SECRET", "").strip():
    raise ImproperlyConfigured(
        "WHATSAPP_APP_SECRET is required in production when WhatsApp integration is enabled."
    )

# 8. Celery & Redis Security in Production
if CELERY_BROKER_URL.startswith("rediss://"):
    import ssl
    if not isinstance(CELERY_BROKER_USE_SSL, dict) or CELERY_BROKER_USE_SSL.get("ssl_cert_reqs") != ssl.CERT_REQUIRED:
        raise ImproperlyConfigured("Production rediss:// broker requires ssl.CERT_REQUIRED verification.")

# 8. Privacy-Conscious Logging
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "[{asctime}] {levelname} [{name}:{lineno}] {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": os.getenv("LOG_LEVEL", "INFO"),
    },
    "loggers": {
        "django.security": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
    },
}
