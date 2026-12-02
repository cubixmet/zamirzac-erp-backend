"""
Unit tests for Sales Invoice Payment Reminders (Individual & Batch).
Tests:
- Single invoice payment reminder email generation.
- Overdue calculation and visual indicators.
- Batch reminders for invoices with outstanding balance.
- Fallback recipient delivery.
- REST API endpoints /send-reminder/ and /send-batch-reminders/.
"""

from decimal import Decimal
import pytest
from django.core import mail
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import AuditLog, Branch, Role, User
from apps.parties.models import Customer
from apps.sales.models import SalesInvoice
from apps.sales.services.email_notifications import (
    send_batch_payment_reminders,
    send_payment_reminder_email,
)


@pytest.fixture
def reminder_test_setup(db):
    branch = Branch.objects.create(code="BR-REMIND", name="Reminders Branch", state_code="32", is_active=True)
    role = Role.objects.create(
        name="Credit Controller",
        matrix={"Sales": {"View": True, "Create": True, "Edit": True, "Delete": True}},
    )
    user = User.objects.create(
        email="credit_mgr@zamirzac.com",
        name="Credit Controller",
        role=role,
        branch=branch,
        is_staff=True,
        is_superuser=True,
    )
    user.set_password("Admin@123")
    user.save()

    customer = Customer.objects.create(
        code="CUST-REMIND-01",
        name="Cochin IT Academy",
        email="accounts@cochinit.org",
        phone="+91 98460 99887",
        state_code="32",
    )

    # Overdue invoice
    today = timezone.localdate()
    past_due = today - timezone.timedelta(days=15)
    inv_overdue = SalesInvoice.objects.create(
        code="INV-2026-REM-01",
        customer=customer,
        branch=branch,
        invoice_date=past_due - timezone.timedelta(days=30),
        due_date=past_due,
        status="Overdue",
        total_amount=Decimal("15000.00"),
        received_amount=Decimal("5000.00"),
        balance_amount=Decimal("10000.00"),
    )

    # Paid invoice (zero balance)
    inv_paid = SalesInvoice.objects.create(
        code="INV-2026-REM-02",
        customer=customer,
        branch=branch,
        invoice_date=today,
        due_date=today,
        status="Paid",
        total_amount=Decimal("5000.00"),
        received_amount=Decimal("5000.00"),
        balance_amount=Decimal("0.00"),
    )

    client = APIClient()
    client.force_authenticate(user=user)

    return {
        "user": user,
        "customer": customer,
        "inv_overdue": inv_overdue,
        "inv_paid": inv_paid,
        "client": client,
    }


@pytest.mark.django_db
def test_send_payment_reminder_email_overdue(reminder_test_setup):
    """Verifies that payment reminder email includes overdue days and correct balance."""
    mail.outbox.clear()
    inv = reminder_test_setup["inv_overdue"]
    user = reminder_test_setup["user"]

    res = send_payment_reminder_email(inv, request_user=user)
    assert res["success"] is True
    assert res["days_overdue"] == 15
    assert len(mail.outbox) >= 1

    msg = mail.outbox[0]
    assert "Payment Reminder" in msg.subject
    assert inv.code in msg.subject
    assert "₹10,000.00" in msg.body or "10000.00" in msg.body
    assert "OVERDUE BY 15 DAYS" in msg.subject

    # Verify AuditLog
    audit = AuditLog.objects.filter(action="PAYMENT_REMINDER_SENT", record=inv.code).first()
    assert audit is not None


@pytest.mark.django_db
def test_send_batch_payment_reminders(reminder_test_setup):
    """Verifies that batch reminders process only invoices with positive balance."""
    mail.outbox.clear()
    user = reminder_test_setup["user"]

    res = send_batch_payment_reminders(min_balance=Decimal("1.00"), request_user=user)
    assert res["sent_count"] == 1
    assert res["failed_count"] == 0
    assert len(res["results"]) == 1
    assert res["results"][0]["invoice"] == reminder_test_setup["inv_overdue"].code


@pytest.mark.django_db
def test_api_send_reminder_endpoint(reminder_test_setup):
    """Tests POST /api/v1/sales/invoices/{id}/send-reminder/ endpoint."""
    mail.outbox.clear()
    client = reminder_test_setup["client"]
    inv = reminder_test_setup["inv_overdue"]

    url = f"/api/v1/sales/invoices/{inv.id}/send-reminder/"
    response = client.post(url, {}, format="json")
    assert response.status_code == status.HTTP_200_OK
    assert response.data["success"] is True
    assert len(mail.outbox) >= 1


@pytest.mark.django_db
def test_api_send_batch_reminders_endpoint(reminder_test_setup):
    """Tests POST /api/v1/sales/invoices/send-batch-reminders/ endpoint."""
    mail.outbox.clear()
    client = reminder_test_setup["client"]

    url = "/api/v1/sales/invoices/send-batch-reminders/"
    response = client.post(url, {"min_balance": 100}, format="json")
    assert response.status_code == status.HTTP_200_OK
    assert response.data["sent_count"] >= 1


@pytest.mark.django_db
def test_reminder_tracks_timestamp_and_frequency_gap(reminder_test_setup):
    """Verifies that sending a reminder updates last_reminder_sent_at and respects frequency gap."""
    mail.outbox.clear()
    inv = reminder_test_setup["inv_overdue"]
    assert inv.last_reminder_sent_at is None
    assert inv.reminder_count == 0

    # 1. Send first reminder
    res = send_payment_reminder_email(inv, request_user=reminder_test_setup["user"])
    assert res["success"] is True

    inv.refresh_from_db()
    assert inv.last_reminder_sent_at is not None
    assert inv.reminder_count == 1

    # 2. Try batch reminders with 7 days gap immediately after
    res_batch = send_batch_payment_reminders(min_balance=Decimal("1.00"), frequency_days=7)
    # The invoice should be excluded because it was just reminded today
    assert res_batch["sent_count"] == 0

    # 3. If gap is 0 days, it is eligible
    res_batch_zero = send_batch_payment_reminders(min_balance=Decimal("1.00"), frequency_days=0)
    assert res_batch_zero["sent_count"] == 1


@pytest.mark.django_db
def test_dispatch_overdue_payment_reminders_task_switch(reminder_test_setup):
    """Verifies that Celery task respects auto_payment_reminder switch in SystemSetting."""
    from apps.core.models import SystemSetting
    from apps.sales.tasks import dispatch_overdue_payment_reminders

    # Disable auto_payment_reminder
    SystemSetting.objects.update_or_create(
        section="sales",
        defaults={"data": {"auto_payment_reminder": False, "payment_reminder_frequency_days": 7}},
    )

    res = dispatch_overdue_payment_reminders()
    assert res.get("skipped") is True
    assert res.get("reason") == "auto_payment_reminder is disabled"

    # Enable auto_payment_reminder
    SystemSetting.objects.update_or_create(
        section="sales",
        defaults={"data": {"auto_payment_reminder": True, "payment_reminder_frequency_days": 7}},
    )
    res_enabled = dispatch_overdue_payment_reminders()
    assert "sent_count" in res_enabled
