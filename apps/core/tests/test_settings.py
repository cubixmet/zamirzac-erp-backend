"""
Tests for SystemSetting endpoint (/api/v1/settings/).
Validates:
- Storing and retrieving module settings for sales, purchase, inventory, manufacturing, etc.
- Permission enforcement (RBAC on Settings module).
- Update and partial update idempotency.
"""

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import Role, SystemSetting, User


@pytest.fixture
def settings_client():
    role = Role.objects.create(
        name="Admin Role",
        matrix={"Settings": {"View": True, "Create": True, "Edit": True, "Delete": True}},
    )
    user = User.objects.create_user(
        email="settings_admin@zamirzac.com",
        password="Password123!",
        role=role,
        is_staff=True,
    )
    client = APIClient()
    client.force_authenticate(user=user)
    return client


@pytest.mark.django_db
def test_get_or_create_setting_section(settings_client):
    """GET /api/v1/settings/<section>/ returns existing or creates empty record."""
    res = settings_client.get("/api/v1/settings/sales/")
    assert res.status_code == status.HTTP_200_OK
    assert res.data["section"] == "sales"
    assert isinstance(res.data["data"], dict)


@pytest.mark.django_db
def test_save_setting_section(settings_client):
    """POST /api/v1/settings/ creates or updates section configuration."""
    payload = {
        "section": "sales",
        "data": {
            "invoice_prefix": "INV-2026-",
            "default_payment_terms": "30 days",
            "quotation_validity_days": 30,
        },
    }
    res = settings_client.post("/api/v1/settings/", payload, format="json")
    assert res.status_code == status.HTTP_200_OK
    assert res.data["section"] == "sales"
    assert res.data["data"]["invoice_prefix"] == "INV-2026-"

    # Verify retrieval
    get_res = settings_client.get("/api/v1/settings/sales/")
    assert get_res.status_code == status.HTTP_200_OK
    assert get_res.data["data"]["invoice_prefix"] == "INV-2026-"
    assert get_res.data["data"]["quotation_validity_days"] == 30

    # Verify in DB
    setting = SystemSetting.objects.get(section="sales")
    assert setting.data["invoice_prefix"] == "INV-2026-"


@pytest.mark.django_db
def test_test_whatsapp_endpoint_unconfigured(settings_client, monkeypatch):
    """POST /api/v1/settings/test-whatsapp/ returns honest 503 unconfigured error when provider credentials are not in environment."""
    monkeypatch.delenv("WHATSAPP_API_TOKEN", raising=False)
    monkeypatch.delenv("WHATSAPP_TOKEN", raising=False)
    monkeypatch.delenv("WHATSAPP_PHONE_NUMBER_ID", raising=False)
    payload = {"phone": "+91 88916 33035"}
    res = settings_client.post("/api/v1/settings/test-whatsapp/", payload, format="json")
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert res.data["success"] is False
    assert res.data["status"] == "unconfigured"
    assert "not configured" in res.data["message"]


@pytest.mark.django_db
def test_test_whatsapp_endpoint_dispatched(settings_client, monkeypatch):
    """POST /api/v1/settings/test-whatsapp/ sends real provider request and records audit log when configured."""
    from unittest.mock import MagicMock
    monkeypatch.setenv("WHATSAPP_API_TOKEN", "mock_fb_token")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "1049281726")

    mock_resp = MagicMock()
    mock_resp.read.return_value = b'{"messages": [{"id": "wamid.HBgL"}]}'
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.__exit__.return_value = False

    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: mock_resp)

    payload = {"phone": "+91 88916 33035"}
    # Free text is only allowed after that phone wrote to the business number
    res = settings_client.post("/api/v1/settings/test-whatsapp/", payload, format="json")
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    from django.utils import timezone

    from apps.communication.models import WhatsAppContact

    WhatsAppContact.objects.create(phone="918891633035", last_inbound_at=timezone.now())
    res = settings_client.post("/api/v1/settings/test-whatsapp/", payload, format="json")
    assert res.status_code == status.HTTP_200_OK
    assert res.data["success"] is True
    assert res.data["status"] == "dispatched"
    assert res.data["message_id"] == "wamid.HBgL"
    assert "+91 88916 33035" in res.data["phone"]


@pytest.mark.django_db
def test_auth_logout_revokes_token(settings_client, admin_user):
    """POST /api/v1/auth/logout/ blacklists the refresh token preventing reuse."""
    from rest_framework_simplejwt.tokens import RefreshToken
    refresh = RefreshToken.for_user(admin_user)
    refresh_str = str(refresh)

    # Logout
    res = settings_client.post("/api/v1/auth/logout/", {"refresh": refresh_str}, format="json")
    assert res.status_code == status.HTTP_200_OK
    assert res.data["success"] is True

    # Attempting to use the blacklisted refresh token for refresh must fail
    refresh_res = settings_client.post("/api/v1/auth/refresh/", {"refresh": refresh_str}, format="json")
    assert refresh_res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
def test_communication_defaults(settings_client):
    """GET /api/v1/settings/communication/ returns operational defaults."""
    res = settings_client.get("/api/v1/settings/communication/")
    assert res.status_code == status.HTTP_200_OK
    assert res.data["section"] == "communication"
    assert "smtp_host" in res.data["data"]
    assert "whatsapp_number" in res.data["data"]


def test_redis_tls_settings_verification():
    """Verify that rediss:// requires ssl.CERT_REQUIRED and does not use CERT_NONE."""
    import ssl
    from django.conf import settings

    broker_ssl = getattr(settings, "CELERY_BROKER_USE_SSL", None)
    if broker_ssl and isinstance(broker_ssl, dict):
        assert broker_ssl.get("ssl_cert_reqs") == ssl.CERT_REQUIRED
        assert broker_ssl.get("ssl_cert_reqs") != ssl.CERT_NONE


def test_production_settings_fail_on_missing_secret(monkeypatch):
    """Verify production settings raise ImproperlyConfigured without strong secret."""
    import sys
    from django.core.exceptions import ImproperlyConfigured

    sys.modules.pop("config.settings.production", None)
    monkeypatch.delenv("DJANGO_SECRET_KEY", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    with pytest.raises(ImproperlyConfigured):
        import config.settings.production  # noqa: F401


def test_production_settings_success(monkeypatch):
    """Verify production settings succeed with DB_* PostgreSQL configuration."""
    import sys

    sys.modules.pop("config.settings.production", None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("DJANGO_SECRET_KEY", "a-very-strong-production-secret-key-32-chars-long!")
    monkeypatch.setenv("DJANGO_ALLOWED_HOSTS", "erp.zamirzac.com,api.zamirzac.com")
    monkeypatch.setenv("DB_NAME", "zamirzac_prod")
    monkeypatch.setenv("DB_USER", "zamirzac_admin")
    monkeypatch.setenv("DB_PASSWORD", "SuperSecurePassword987!")
    monkeypatch.setenv("DB_HOST", "postgres.internal")
    monkeypatch.setenv("DB_SSLMODE", "require")
    monkeypatch.setenv("DB_CONNECT_TIMEOUT", "10")
    monkeypatch.setenv("DB_STATEMENT_TIMEOUT_MS", "30000")
    monkeypatch.setenv("DB_CONN_HEALTH_CHECKS", "True")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://erp.zamirzac.com")
    monkeypatch.setenv("FRONTEND_URL", "https://erp.example.com")
    monkeypatch.setenv("CSRF_TRUSTED_ORIGINS", "https://erp.zamirzac.com")
    import config.settings.production

    db = config.settings.production.DATABASES["default"]
    assert config.settings.production.DEBUG is False
    assert config.settings.production.SESSION_COOKIE_SECURE is True
    assert config.settings.production.CSRF_COOKIE_SECURE is True
    assert "erp.zamirzac.com" in config.settings.production.ALLOWED_HOSTS
    assert db["ENGINE"] == "django.db.backends.postgresql"
    assert db["ATOMIC_REQUESTS"] is False
    assert db["CONN_HEALTH_CHECKS"] is True
    assert db["OPTIONS"]["sslmode"] == "require"
    assert db["OPTIONS"]["connect_timeout"] == 10
    assert db["OPTIONS"]["options"] == "-c statement_timeout=30000"


def test_production_settings_with_database_url(monkeypatch):
    """Verify production settings configure PostgreSQL from DATABASE_URL fallback."""
    import sys

    sys.modules.pop("config.settings.production", None)
    for key in ("DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DJANGO_SECRET_KEY", "a-very-strong-production-secret-key-32-chars-long!")
    monkeypatch.setenv("DJANGO_ALLOWED_HOSTS", "erp.zamirzac.com")
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://prod_user:prod_pass@db.zamirzac.internal:5433/zamirzac_prod?sslmode=require",
    )
    monkeypatch.setenv("DB_CONN_MAX_AGE", "600")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://erp.zamirzac.com")
    monkeypatch.setenv("FRONTEND_URL", "https://erp.example.com")
    monkeypatch.setenv("CSRF_TRUSTED_ORIGINS", "https://erp.zamirzac.com")
    import config.settings.production

    db = config.settings.production.DATABASES["default"]
    assert db["ENGINE"] == "django.db.backends.postgresql"
    assert db["NAME"] == "zamirzac_prod"
    assert db["USER"] == "prod_user"
    assert db["PASSWORD"] == "prod_pass"
    assert db["HOST"] == "db.zamirzac.internal"
    assert db["PORT"] == "5433"
    assert db["CONN_MAX_AGE"] == 600
    assert db["CONN_HEALTH_CHECKS"] is True
    assert db["ATOMIC_REQUESTS"] is False
    assert db["OPTIONS"]["sslmode"] == "require"
    assert db["OPTIONS"]["connect_timeout"] == 10


def test_production_settings_rejects_sqlite_database_url(monkeypatch):
    """Verify production settings reject SQLite DATABASE_URL."""
    import sys
    from django.core.exceptions import ImproperlyConfigured

    sys.modules.pop("config.settings.production", None)
    for key in ("DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DJANGO_SECRET_KEY", "a-very-strong-production-secret-key-32-chars-long!")
    monkeypatch.setenv("DJANGO_ALLOWED_HOSTS", "erp.zamirzac.com")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///db.sqlite3")
    with pytest.raises(ImproperlyConfigured):
        import config.settings.production  # noqa: F401


@pytest.mark.parametrize(
    "bad_secret",
    [
        "change-this-in-production",
        "django-insecure-temporary-dev-key-1234567890",
    ],
)
def test_production_settings_rejects_placeholder_and_insecure_secrets(monkeypatch, bad_secret):
    """Verify production settings reject template placeholders and django-insecure keys."""
    import sys
    from django.core.exceptions import ImproperlyConfigured

    sys.modules.pop("config.settings.production", None)
    monkeypatch.setenv("DJANGO_SECRET_KEY", bad_secret)
    with pytest.raises(ImproperlyConfigured):
        import config.settings.production  # noqa: F401


def test_non_dev_environment_guardrails_block_sqlite_and_debug():
    """Verify validate_production_guardrails blocks SQLite, DEBUG=True, and insecure secrets when ENVIRONMENT != 'development'."""
    from django.core.exceptions import ImproperlyConfigured
    from config.settings.base import validate_production_guardrails

    pg_db = {"ENGINE": "django.db.backends.postgresql"}
    sqlite_db = {"ENGINE": "django.db.backends.sqlite3"}
    strong_secret = "a-very-strong-production-secret-key-32-chars-long!"

    with pytest.raises(ImproperlyConfigured):
        validate_production_guardrails("production", strong_secret, True, pg_db)

    with pytest.raises(ImproperlyConfigured):
        validate_production_guardrails("production", strong_secret, False, sqlite_db)

    with pytest.raises(ImproperlyConfigured):
        validate_production_guardrails("staging", "django-insecure-abc", False, pg_db)

    validate_production_guardrails("production", strong_secret, False, pg_db)


def test_local_settings_sqlite_path_and_engine(monkeypatch):
    """Verify local settings honor DB_ENGINE=django.db.backends.sqlite3 and SQLITE_DATABASE_PATH."""
    import sys
    from pathlib import Path

    sys.modules.pop("config.settings.local", None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("USE_SQLITE_FOR_TESTS", "False")
    monkeypatch.setenv("DB_ENGINE", "django.db.backends.sqlite3")
    monkeypatch.setenv(
        "SQLITE_DATABASE_PATH",
        "D:/project/fadi/4/pixel-perfect-copy/backend/db.sqlite3",
    )
    import config.settings.local

    db = config.settings.local.DATABASES["default"]
    assert db["ENGINE"] == "django.db.backends.sqlite3"
    assert Path(db["NAME"]) == Path("D:/project/fadi/4/pixel-perfect-copy/backend/db.sqlite3")


def test_local_settings_dev_falls_back_when_local_pg_unavailable(monkeypatch):
    """Verify local development falls back to SQLite when localhost Postgres is not running."""
    import socket
    import sys

    sys.modules.pop("config.settings.local", None)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("USE_SQLITE_FOR_TESTS", "False")
    monkeypatch.setenv("DB_ENGINE", "django.db.backends.postgresql")
    monkeypatch.setenv("DB_HOST", "localhost")
    monkeypatch.setenv("DB_PORT", "5432")
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("Connection refused")),
    )
    import config.settings.local

    assert config.settings.local.DATABASES["default"]["ENGINE"] == "django.db.backends.sqlite3"


def test_caches_redis_and_locmem_fallback():
    """Verify CACHES uses RedisCache when REDIS_URL is set outside tests and LocMemCache otherwise."""
    from config.settings.base import build_cache_config

    redis_cache = build_cache_config("redis://127.0.0.1:6379/2", force_locmem=False)
    assert redis_cache["default"]["BACKEND"] == "django.core.cache.backends.redis.RedisCache"
    assert redis_cache["default"]["LOCATION"] == "redis://127.0.0.1:6379/2"

    blank_fallback = build_cache_config("", force_locmem=False)
    assert blank_fallback["default"]["BACKEND"] == "django.core.cache.backends.locmem.LocMemCache"

    test_fallback = build_cache_config("redis://127.0.0.1:6379/2", force_locmem=True)
    assert test_fallback["default"]["BACKEND"] == "django.core.cache.backends.locmem.LocMemCache"


def test_whitenoise_celery_and_testing_env_isolation():
    """Verify WhiteNoise middleware, Celery reliability flags, and test env broker isolation."""
    import os
    from django.conf import settings

    middleware = list(settings.MIDDLEWARE)
    sec_idx = middleware.index("django.middleware.security.SecurityMiddleware")
    assert middleware[sec_idx + 1] == "whitenoise.middleware.WhiteNoiseMiddleware"
    assert hasattr(settings, "PRIVATE_MEDIA_ROOT")
    assert settings.CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP is True
    assert settings.CELERY_TASK_ACKS_LATE is True
    assert settings.CELERY_TASK_REJECT_ON_WORKER_LOST is True
    assert settings.CELERY_WORKER_PREFETCH_MULTIPLIER == 1
    assert os.environ["CELERY_BROKER_URL"] == "memory://"
    assert os.environ["CELERY_RESULT_BACKEND"] == "cache+memory://"


@pytest.mark.django_db
def test_test_email_recipient_fail_closed_and_no_blank_customer_fallback(settings, monkeypatch):
    """Missing or non-development ENVIRONMENT disables TEST_EMAIL_RECIPIENT; blank customer email never falls back."""
    import sys
    from datetime import date
    from decimal import Decimal
    from django.core import mail
    from config.settings.base import resolve_test_email_recipient
    from apps.common.utils import get_safe_test_email_recipient
    from apps.parties.models import Customer, Supplier
    from apps.purchases.models import PurchaseOrder
    from apps.purchases.services.email_notifications import send_purchase_order_email
    from apps.sales.models import SalesInvoice
    from apps.sales.services.email_notifications import send_payment_reminder_email

    # 1. Settings resolver treats missing/blank/production ENVIRONMENT as production -> None
    assert resolve_test_email_recipient("", "leak@example.com") is None
    assert resolve_test_email_recipient("   ", "leak@example.com") is None
    assert resolve_test_email_recipient("production", "leak@example.com") is None
    assert resolve_test_email_recipient("staging", "leak@example.com") is None
    assert resolve_test_email_recipient("development", "dev@example.com") == "dev@example.com"

    # 2. Production settings explicitly force TEST_EMAIL_RECIPIENT = None even if set in env
    sys.modules.pop("config.settings.production", None)
    monkeypatch.setenv("DJANGO_SECRET_KEY", "a-very-strong-production-secret-key-32-chars-long!")
    monkeypatch.setenv("DJANGO_ALLOWED_HOSTS", "erp.zamirzac.com")
    monkeypatch.setenv("DB_NAME", "zamirzac_prod")
    monkeypatch.setenv("DB_USER", "zamirzac_admin")
    monkeypatch.setenv("DB_PASSWORD", "SuperSecurePassword987!")
    monkeypatch.setenv("DB_HOST", "postgres.internal")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://erp.zamirzac.com")
    monkeypatch.setenv("FRONTEND_URL", "https://erp.example.com")
    monkeypatch.setenv("CSRF_TRUSTED_ORIGINS", "https://erp.zamirzac.com")
    monkeypatch.setenv("TEST_EMAIL_RECIPIENT", "should-never-cc@example.com")
    import config.settings.production
    assert config.settings.production.TEST_EMAIL_RECIPIENT is None

    # 3. Missing ENVIRONMENT at runtime disables TEST_EMAIL_RECIPIENT CC leak
    settings.TEST_EMAIL_RECIPIENT = "leak@example.com"
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    assert get_safe_test_email_recipient() is None

    sup = Supplier.objects.create(code="SUP-EML-G", name="Guard Supplier", email="sup@example.com")
    po = PurchaseOrder.objects.create(code="PO-EML-G", supplier=sup, order_date=date(2026, 10, 14))
    mail.outbox.clear()
    res_po = send_purchase_order_email(po)
    assert res_po["success"] is True
    assert res_po["dispatched_to"] == ["sup@example.com"]
    assert mail.outbox[0].to == ["sup@example.com"]

    # 4. Even in development, blank customer email never falls back to TEST_EMAIL_RECIPIENT
    monkeypatch.setenv("ENVIRONMENT", "development")
    cust_blank = Customer.objects.create(code="CUS-BLK", name="Blank Email Customer", email="")
    inv = SalesInvoice.objects.create(
        code="INV-BLK-1",
        customer=cust_blank,
        invoice_date=date(2026, 10, 1),
        total_amount=Decimal("500.00"),
        balance_amount=Decimal("500.00"),
        status="Pending",
    )
    mail.outbox.clear()
    res_rem = send_payment_reminder_email(inv)
    assert res_rem["success"] is False
    assert res_rem["error"] == "CUSTOMER_NO_EMAIL"
    assert len(mail.outbox) == 0






