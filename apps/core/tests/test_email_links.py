"""Every link in an outgoing email must use FRONTEND_URL, whatever Origin the request carries."""

import importlib
import re
import sys

import pytest
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from rest_framework.test import APIClient

from apps.core.models import AuditLog, Role, User
from apps.hr.models import Employee

LIVE = "https://erp.example.com"


@pytest.fixture
def api(db, settings):
    settings.FRONTEND_URL = LIVE
    cache.clear()
    mail.outbox.clear()
    Role.objects.create(name="General Staff")
    admin = User.objects.create_superuser(email="root@example.com", password="StrongPass123!", name="Root")
    client = APIClient(HTTP_ORIGIN="http://localhost:8080")
    client.force_authenticate(admin)
    return client


def reset_cooldown():
    mail.outbox.clear()
    cache.clear()
    AuditLog.objects.all().delete()


def assert_only_live_links():
    assert len(mail.outbox) == 1
    msg = mail.outbox[0]
    for body in [msg.body, *(alt[0] for alt in msg.alternatives)]:
        links = re.findall(r"https?://[^\s\"'<>]+", body)
        assert links and all(link.startswith(LIVE) for link in links), links


def test_create_employee_and_resend_welcome(api):
    res = api.post("/api/v1/hr/employees/", {"code": "EMP-L1", "name": "Link Test", "email": "link@example.com"}, format="json")
    assert res.status_code == 201, res.data
    assert_only_live_links()

    reset_cooldown()
    emp = Employee.objects.get(email="link@example.com")
    assert api.post(f"/api/v1/hr/employees/{emp.id}/resend-welcome/").status_code == 200
    assert_only_live_links()


def test_create_user_resend_welcome_and_reset_link(api):
    role = Role.objects.get(name="General Staff")
    res = api.post("/api/v1/users/", {"email": "user@example.com", "name": "User", "role": role.id}, format="json")
    assert res.status_code == 201, res.data
    assert_only_live_links()

    user_id = User.objects.get(email="user@example.com").id
    for action in ("resend-welcome", "send-reset-link"):
        reset_cooldown()
        res = api.post(f"/api/v1/users/{user_id}/{action}/")
        assert res.status_code == 200, res.data
        assert_only_live_links()


def test_forgot_password(api):
    assert api.post("/api/v1/auth/forgot-password/", {"email": "root@example.com"}, format="json").status_code == 200
    assert_only_live_links()


@pytest.mark.parametrize("url", ["", "http://localhost:8080", "https://localhost", "http://erp.example.com"])
def test_production_rejects_non_public_frontend_url(monkeypatch, url):
    for key, value in {
        "DJANGO_SECRET_KEY": "a-very-strong-production-secret-key-32-chars-long!",
        "DJANGO_ALLOWED_HOSTS": "erp.example.com",
        "DB_NAME": "x", "DB_USER": "x", "DB_PASSWORD": "SuperSecurePassword987!", "DB_HOST": "postgres.internal",
        "CORS_ALLOWED_ORIGINS": LIVE, "CSRF_TRUSTED_ORIGINS": LIVE, "FRONTEND_URL": url,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delitem(sys.modules, "config.settings.production", raising=False)
    with pytest.raises(ImproperlyConfigured, match="FRONTEND_URL"):
        importlib.import_module("config.settings.production")
