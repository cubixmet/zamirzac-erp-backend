"""Rules that keep the WhatsApp number safe: consent, STOP, approval, pausing, no repeats."""

import json
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.communication import tasks
from apps.communication.models import MessageTemplate, WhatsAppChannelState, WhatsAppContact, WhatsAppMessage
from apps.communication.services import automation, templates
from apps.communication.services.whatsapp import MetaWhatsAppClient
from apps.core.models import User
from apps.parties.models import Customer
from apps.sales.models import SalesInvoice, SalesOrder

pytestmark = pytest.mark.django_db


@pytest.fixture
def customer():
    return Customer.objects.create(
        code="CUST-W1", name="Asha Stores", phone="98460 12345", whatsapp_opt_in=True, whatsapp_opt_in_at=timezone.now()
    )


@pytest.fixture
def meta(monkeypatch, settings):
    """A connected number: approved templates, and a list of what would go to Meta."""
    settings.WHATSAPP_SIMULATE = False
    monkeypatch.setenv("WHATSAPP_API_TOKEN", "t")
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "1")
    MessageTemplate.objects.filter(code__startswith="WA-").update(meta_status="APPROVED")
    calls = []
    result = {"value": None}

    def send(self, **kwargs):
        calls.append(kwargs)
        return result["value"] or {"success": True, "message_id": f"wamid.{len(calls)}"}

    monkeypatch.setattr(MetaWhatsAppClient, "send_message", send)
    calls_and_result = type("Meta", (), {"calls": calls, "result": result})
    return calls_and_result


def invoice(customer, days_late=0, **kwargs):
    today = timezone.localdate()
    values = {
        "code": f"INV-T-{SalesInvoice.objects.count() + 1}",
        "customer": customer,
        "invoice_date": today - timedelta(days=30),
        "due_date": today - timedelta(days=days_late),
        "status": "Pending",
        **kwargs,
    }
    inv = SalesInvoice.objects.create(**values)
    SalesInvoice.objects.filter(pk=inv.pk).update(total_amount=Decimal("500"), balance_amount=Decimal("500"))
    inv.refresh_from_db()
    return inv


def event(**value):
    return {"entry": [{"changes": [{"field": "messages", "value": value}]}]}


def inbound(text, wamid="wamid.in1", phone="919846012345"):
    return event(messages=[{"from": phone, "id": wamid, "type": "text", "text": {"body": text}}])


def post(payload):
    return APIClient().post(
        "/api/v1/communication/webhook/", data=json.dumps(payload), content_type="application/json"
    )


def test_invoice_message_uses_template_values_and_goes_once(customer, meta, django_capture_on_commit_callbacks):
    inv = invoice(customer)
    for _ in range(2):
        with django_capture_on_commit_callbacks(execute=True):
            tasks.dispatch_invoice_whatsapp(inv.id)
    assert len(meta.calls) == 1
    values = [p["text"] for p in meta.calls[0]["components"][0]["parameters"]]
    assert values[0] == "Asha Stores" and values[1] == inv.code and "₹500.00" in values
    assert "{{" not in WhatsAppMessage.objects.get().body


@pytest.mark.parametrize("change", ["no_consent", "stopped", "unapproved", "paused", "rule_off", "non_gst"])
def test_nothing_is_sent_without_permission(customer, meta, change, django_capture_on_commit_callbacks):
    inv = invoice(customer, is_non_gst=change == "non_gst")
    if change == "no_consent":
        Customer.objects.update(whatsapp_opt_in=False)
    elif change == "stopped":
        WhatsAppContact.objects.create(phone="919846012345", opted_out_at=timezone.now())
    elif change == "unapproved":
        MessageTemplate.objects.update(meta_status="PENDING")
    elif change == "paused":
        WhatsAppChannelState.pause("test")
    elif change == "rule_off":
        automation.AutomationRule.objects.update(is_active=False)
    with django_capture_on_commit_callbacks(execute=True):
        tasks.dispatch_invoice_whatsapp(inv.id)
    assert not meta.calls and not WhatsAppMessage.objects.exists()


def test_not_connected_does_not_pretend_to_send(customer, settings):
    settings.WHATSAPP_SIMULATE = False
    assert tasks.dispatch_invoice_whatsapp(invoice(customer).id)["reason"] == "NOT_CONFIGURED"
    msg = WhatsAppMessage.objects.create(code="M1", recipient_name="A", recipient_phone="9846012345", body="x")
    tasks.dispatch_whatsapp_message(msg.id)
    msg.refresh_from_db()
    assert msg.status == "Failed" and msg.error_code == "NOT_CONFIGURED"


def test_reminders_only_on_fixed_days_and_only_unpaid(customer, meta, django_capture_on_commit_callbacks):
    due = [invoice(customer, days_late=d) for d in (0, 3, 10)]
    for d in (-2, 1, 4, 30):
        invoice(customer, days_late=d)
    paid = invoice(customer, days_late=3)
    SalesInvoice.objects.filter(pk=paid.pk).update(status="Paid", balance_amount=0)
    for _ in range(2):
        with django_capture_on_commit_callbacks(execute=True):
            tasks.dispatch_overdue_reminders_whatsapp()
    assert set(WhatsAppMessage.objects.values_list("document_reference", flat=True)) == {i.code for i in due}
    assert len(meta.calls) == 3


def test_reminder_is_dropped_when_paid_before_sending(customer, meta):
    inv = invoice(customer, days_late=3)
    tasks.dispatch_overdue_reminders_whatsapp()
    SalesInvoice.objects.filter(pk=inv.pk).update(status="Paid", balance_amount=0)
    msg = WhatsAppMessage.objects.get()
    tasks.dispatch_whatsapp_message(msg.id)
    msg.refresh_from_db()
    assert msg.error_code == "NOTHING_DUE" and not meta.calls


def test_order_status_messages(customer, meta, django_capture_on_commit_callbacks):
    order = SalesOrder.objects.create(code="SO-T1", customer=customer, order_date=timezone.localdate())
    with django_capture_on_commit_callbacks(execute=True):
        for status in ("Confirmed", "In production", "Ready to dispatch", "Ready to dispatch", "Delivered", "Invoiced"):
            tasks.notify_order_status(order.id, status)
    assert len(meta.calls) == 3


def test_stop_and_start(customer):
    other = Customer.objects.create(code="CUST-W2", name="Never agreed", phone="+91 9846012345")
    assert post(inbound("Stop.")).status_code == 200
    customer.refresh_from_db()
    assert not customer.whatsapp_opt_in and automation.has_opted_out(customer.phone)
    assert WhatsAppMessage.objects.filter(direction="Inbound", body="Stop.").count() == 1

    user = User.objects.create_superuser(email="w@example.com", name="W", password="Password123!")
    client = APIClient()
    client.force_authenticate(user)
    url = f"/api/v1/parties/customers/{customer.id}/"
    assert client.patch(url, {"whatsapp_opt_in": True}, format="json").status_code == 400

    post(inbound("START", "wamid.in2"))
    customer.refresh_from_db()
    other.refresh_from_db()
    assert customer.whatsapp_opt_in and not other.whatsapp_opt_in

    # A new phone number has not agreed to anything
    assert client.patch(url, {"phone": "9846099999"}, format="json").status_code == 200
    customer.refresh_from_db()
    assert not customer.whatsapp_opt_in


def test_unknown_sender_text_is_not_stored():
    post(inbound("hello", phone="919999999999"))
    assert not WhatsAppMessage.objects.exists()
    assert automation.in_reply_window("9999999999")


@pytest.mark.parametrize("code,forever", [("131048", False), ("368", True), ("190", True)])
def test_trouble_at_meta_stops_everything(customer, meta, code, forever):
    meta.result["value"] = {"success": False, "error_code": code, "message": "no"}
    WhatsAppContact.objects.create(phone="919846012345", last_inbound_at=timezone.now())
    for n in range(2):
        msg = WhatsAppMessage.objects.create(code=f"M{n}", recipient_name="A", recipient_phone="9846012345", body="x")
        tasks.dispatch_whatsapp_message(msg.id)
    state = WhatsAppChannelState.current()
    assert len(meta.calls) == 1 and state.is_paused and (state.paused_until is None) == forever


def test_free_text_needs_a_recent_reply_and_limit(meta, settings):
    msg = WhatsAppMessage(recipient_phone="9846012345", body="x", trigger_type="Manual")
    assert automation.blocked_reason(msg)[0] == "OUTSIDE_24H"
    WhatsAppContact.objects.create(phone="919846012345", last_inbound_at=timezone.now())
    assert automation.blocked_reason(msg) is None
    settings.WHATSAPP_DAILY_LIMIT = 0
    assert automation.blocked_reason(msg)[0] == "DAILY_LIMIT"


def test_unclear_answer_is_not_sent_again(meta, monkeypatch):
    def timeout(self, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(MetaWhatsAppClient, "send_message", timeout)
    WhatsAppContact.objects.create(phone="919846012345", last_inbound_at=timezone.now())
    msg = WhatsAppMessage.objects.create(code="M1", recipient_name="A", recipient_phone="9846012345", body="x")
    tasks.dispatch_whatsapp_message(msg.id)
    msg.refresh_from_db()
    assert msg.status == "Failed" and msg.error_code == "NO_ANSWER"


def test_late_status_does_not_go_backwards():
    WhatsAppMessage.objects.create(code="M1", recipient_name="A", body="x", provider_message_id="w1", status="Sent")
    for status in ("read", "delivered", "sent"):
        post(event(statuses=[{"id": "w1", "status": status}]))
    assert WhatsAppMessage.objects.get().status == "Read"


def test_webhook_is_closed_without_secret_and_passes_events_on(settings, monkeypatch):
    sent = []
    monkeypatch.setattr(tasks.forward_whatsapp_webhook, "delay", lambda *a: sent.append(a))
    settings.WHATSAPP_WEBHOOK_FORWARD_URLS = ["https://print.example/webhook/", "https://csc.example/webhook/"]
    post(inbound("hi"))
    post(inbound("hi"))  # Meta repeats events
    assert [s[0] for s in sent] == settings.WHATSAPP_WEBHOOK_FORWARD_URLS
    settings.WHATSAPP_SIMULATE = False
    monkeypatch.delenv("WHATSAPP_APP_SECRET", raising=False)
    assert post(inbound("STOP", "x")).status_code == 403


def test_template_sync_needs_the_same_text_and_utility(monkeypatch):
    rows = []
    for tpl in MessageTemplate.objects.filter(code__startswith="WA-"):
        text, names = templates.meta_body(tpl.body)
        assert names and not text.startswith("{{") and not text.endswith("}}")
        rows.append(
            {
                "name": tpl.meta_template_name,
                "language": "en",
                "status": "APPROVED",
                "category": "MARKETING" if tpl.code == "WA-ORDER" else "UTILITY",
                "components": [{"type": "BODY", "text": "other" if tpl.code == "WA-REMINDER" else text}],
            }
        )
    monkeypatch.setattr(templates, "_call", lambda *a, **k: {"data": rows})
    result = templates.sync_templates()
    assert result["erp_invoice_created_v1"] == "APPROVED"
    assert result["erp_order_update_v1"] == result["erp_payment_reminder_v1"] == "REJECTED"


def test_status_endpoint_and_resume():
    user = User.objects.create_superuser(email="w@example.com", name="W", password="Password123!")
    client = APIClient()
    client.force_authenticate(user)
    WhatsAppChannelState.pause("test")
    url = "/api/v1/communication/whatsapp-status/"
    assert client.get(url).data["paused"] is True
    assert client.post(url, {"action": "resume"}, format="json").data["paused"] is False
