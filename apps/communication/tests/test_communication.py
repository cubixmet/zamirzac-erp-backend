"""
Unit and integration tests for Communication and WhatsApp Automation module.
"""

import hmac
import hashlib
import json
import pytest
from rest_framework.test import APIClient
from apps.communication.models import WhatsAppMessage
from apps.communication.services.whatsapp import normalize_phone_number, render_template_placeholders, MetaWhatsAppClient
from apps.communication.tasks import dispatch_whatsapp_message


@pytest.fixture
def api_client():
    client = APIClient()
    from apps.core.models import User, Role
    role, _ = Role.objects.get_or_create(
        name="Automation Admin",
        defaults={"matrix": {"Automation": {"View": True, "Create": True, "Edit": True, "Delete": True}}},
    )
    user, _ = User.objects.get_or_create(email="admin@zamirzac.com", defaults={"name": "Admin", "role": role})
    client.force_authenticate(user=user)
    return client


def test_phone_number_normalization():
    assert normalize_phone_number("9846012345") == "919846012345"
    assert normalize_phone_number("09846012345") == "919846012345"
    assert normalize_phone_number("919846012345") == "919846012345"
    assert normalize_phone_number("+91 98460 12345") == "919846012345"
    assert normalize_phone_number("") == ""


def test_template_placeholder_rendering():
    tpl = "Namaskaram {{customer_name}}, invoice {{invoice_number}} for {{amount}} is due on {{due_date}}."
    ctx = {
        "customer_name": "Fr. Joseph",
        "invoice_number": "INV-2610",
        "amount": "₹48,260.00",
        "due_date": "2026-09-30",
    }
    rendered = render_template_placeholders(tpl, ctx)
    assert "Namaskaram Fr. Joseph" in rendered
    assert "invoice INV-2610" in rendered
    assert "₹48,260.00" in rendered


@pytest.mark.django_db
def test_meta_client_simulation_mode(monkeypatch):
    """When credentials are absent, client runs in safe simulation mode."""
    monkeypatch.delenv("WHATSAPP_API_TOKEN", raising=False)
    monkeypatch.delenv("WHATSAPP_PHONE_NUMBER_ID", raising=False)

    client = MetaWhatsAppClient()
    assert not client.is_configured
    res = client.send_message(to_phone="+91 98460 12345", body="Test simulated message")
    assert res["success"] is True
    assert res["simulated"] is True
    assert "wamid.SIMULATED_" in res["message_id"]


@pytest.mark.django_db
def test_webhook_get_verification(api_client, monkeypatch):
    """GET /api/v1/communication/webhook/ returns challenge when verify token matches."""
    monkeypatch.setenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "test_secret_token_123")
    url = "/api/v1/communication/webhook/?hub.mode=subscribe&hub.verify_token=test_secret_token_123&hub.challenge=test_challenge_code_999"
    resp = api_client.get(url)
    assert resp.status_code == 200
    assert resp.content.decode("utf-8") == "test_challenge_code_999"

    # Invalid token returns 403
    bad_url = "/api/v1/communication/webhook/?hub.mode=subscribe&hub.verify_token=wrong_token&hub.challenge=test_challenge_code_999"
    bad_resp = api_client.get(bad_url)
    assert bad_resp.status_code == 403


@pytest.mark.django_db
def test_webhook_post_delivery_status_update(api_client):
    """POST /api/v1/communication/webhook/ updates message status to Delivered."""
    wamid = "wamid.HBgLMjAyNjEwMjEwMDAx"
    msg = WhatsAppMessage.objects.create(
        code="MSG-TEST-001",
        channel="WhatsApp",
        recipient_name="St. Thomas School",
        recipient_phone="919846012345",
        body="Invoice details",
        provider_message_id=wamid,
        status="Sent",
    )

    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "1049281726",
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "statuses": [
                                {
                                    "id": wamid,
                                    "status": "delivered",
                                    "timestamp": "1729500000",
                                    "recipient_id": "919846012345",
                                }
                            ],
                        },
                        "field": "messages",
                    }
                ],
            }
        ],
    }

    resp = api_client.post(
        "/api/v1/communication/webhook/",
        data=json.dumps(payload),
        content_type="application/json",
    )
    assert resp.status_code == 200
    msg.refresh_from_db()
    assert msg.status == "Delivered"
    assert msg.delivered_at is not None


@pytest.mark.django_db
def test_dispatch_whatsapp_message_task():
    """Celery task dispatches message and updates status to Sent."""
    msg = WhatsAppMessage.objects.create(
        code="MSG-TASK-001",
        channel="WhatsApp",
        recipient_name="Rajagiri School",
        recipient_phone="919846012345",
        body="Payment reminder test",
        status="Queued",
    )

    res = dispatch_whatsapp_message(msg.id)
    assert res["success"] is True
    msg.refresh_from_db()
    assert msg.status == "Sent"
    assert msg.provider_message_id is not None
    assert msg.dispatched_at is not None


@pytest.mark.django_db
def test_communication_viewsets_and_stats(api_client):
    """Tests DRF message listing, stats endpoint, and manual compose action."""
    # Compose message
    compose_payload = {
        "phone": "+91 98460 99999",
        "recipient_name": "Test Customer",
        "body": "Welcome to Zamirzac Solutions",
        "channel": "WhatsApp",
    }
    comp_res = api_client.post("/api/v1/communication/messages/compose/", compose_payload, format="json")
    assert comp_res.status_code == 201
    assert comp_res.data["success"] is True

    # List messages
    list_res = api_client.get("/api/v1/communication/messages/")
    assert list_res.status_code == 200
    assert len(list_res.data["results"]) >= 1

    # Stats endpoint
    stats_res = api_client.get("/api/v1/communication/stats/")
    assert stats_res.status_code == 200
    assert "kpis" in stats_res.data
    assert "chart" in stats_res.data


@pytest.mark.django_db
def test_communication_rbac_blocks_unauthorized_user():
    """Users without Automation permission receive 403 Forbidden."""
    from apps.core.models import Role, User

    no_perm_role = Role.objects.create(name="Basic Staff", matrix={"Dashboard": {"View": True}})
    user = User.objects.create_user(email="basic_comm@zamirzac.com", name="Basic", password="Password123!", role=no_perm_role)
    client = APIClient()
    client.force_authenticate(user=user)

    assert client.get("/api/v1/communication/messages/").status_code == 403
    assert client.get("/api/v1/communication/stats/").status_code == 403
    assert client.post("/api/v1/communication/messages/compose/", {"phone": "9846012345", "body": "Hi"}, format="json").status_code == 403


@pytest.mark.django_db
def test_webhook_hmac_signature_enforced_when_secret_configured(monkeypatch):
    """Missing or invalid X-Hub-Signature-256 is rejected with 401 when WHATSAPP_APP_SECRET is set."""
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "super_secret_app_key_for_test")
    client = APIClient()
    body = json.dumps({"entry": []}).encode("utf-8")

    # Missing signature header must NOT bypass verification
    resp_missing = client.post("/api/v1/communication/webhook/", data=body, content_type="application/json")
    assert resp_missing.status_code == 401

    # Valid signature passes
    sig = "sha256=" + hmac.new(b"super_secret_app_key_for_test", body, hashlib.sha256).hexdigest()
    resp_valid = client.post(
        "/api/v1/communication/webhook/",
        data=body,
        content_type="application/json",
        HTTP_X_HUB_SIGNATURE_256=sig,
    )
    assert resp_valid.status_code == 200

    # Malformed signature header (no sha256= prefix) is rejected with 401
    resp_malformed = client.post(
        "/api/v1/communication/webhook/",
        data=body,
        content_type="application/json",
        HTTP_X_HUB_SIGNATURE_256="badheadervalue",
    )
    assert resp_malformed.status_code == 401

    # Invalid signature with sha256= prefix is rejected with 401
    resp_invalid = client.post(
        "/api/v1/communication/webhook/",
        data=body,
        content_type="application/json",
        HTTP_X_HUB_SIGNATURE_256="sha256=" + ("0" * 64),
    )
    assert resp_invalid.status_code == 401

    # Tampered payload signed for original body is rejected with 401
    tampered_body = json.dumps({"entry": [{"id": "tampered"}]}).encode("utf-8")
    resp_tampered = client.post(
        "/api/v1/communication/webhook/",
        data=tampered_body,
        content_type="application/json",
        HTTP_X_HUB_SIGNATURE_256=sig,
    )
    assert resp_tampered.status_code == 401


@pytest.mark.django_db
def test_webhook_get_verification_fails_closed_when_token_empty(monkeypatch):
    """GET webhook verification must reject requests when WHATSAPP_WEBHOOK_VERIFY_TOKEN is empty."""
    monkeypatch.delenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN", raising=False)
    client = APIClient()
    url = "/api/v1/communication/webhook/?hub.mode=subscribe&hub.verify_token=zamirzac_meta_wh_verify_2026&hub.challenge=12345"
    resp = client.get(url)
    assert resp.status_code == 403


def test_production_settings_require_whatsapp_app_secret_when_enabled(monkeypatch):
    """Production settings fail closed if WhatsApp is enabled without WHATSAPP_APP_SECRET."""
    import sys
    from django.core.exceptions import ImproperlyConfigured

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
    monkeypatch.setenv("WHATSAPP_API_TOKEN", "live_wa_token")
    monkeypatch.delenv("WHATSAPP_APP_SECRET", raising=False)

    with pytest.raises(ImproperlyConfigured, match="WHATSAPP_APP_SECRET"):
        import config.settings.production  # noqa: F401
    sys.modules.pop("config.settings.production", None)


@pytest.mark.django_db
def test_webhook_get_non_ascii_verify_token_returns_403(monkeypatch):
    """Non-ASCII verify tokens must be compared as UTF-8 bytes without raising 500."""
    monkeypatch.setenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "verify_secret_123")
    client = APIClient()

    resp_bad = client.get(
        "/api/v1/communication/webhook/",
        {"hub.mode": "subscribe", "hub.verify_token": "tok\u00e9n_non_ascii", "hub.challenge": "abc"},
    )
    assert resp_bad.status_code == 403

    monkeypatch.setenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "tok\u00e9n_non_ascii")
    resp_ok = client.get(
        "/api/v1/communication/webhook/",
        {"hub.mode": "subscribe", "hub.verify_token": "tok\u00e9n_non_ascii", "hub.challenge": "abc"},
    )
    assert resp_ok.status_code == 200
    assert resp_ok.content == b"abc"
