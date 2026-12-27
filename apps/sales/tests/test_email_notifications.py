"""
Unit tests for Sales Invoice and Customer Payment Email Notifications.
Tests HTML/plain text generation, outbox delivery, API endpoints,
and error handling.
"""

from decimal import Decimal
import pytest
from django.core import mail
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Branch, Company, Role, User
from apps.parties.models import Customer
from apps.sales.models import CustomerPayment, SalesInvoice, SalesInvoiceLine
from apps.sales.services.email_notifications import (
    send_customer_payment_receipt_email,
    send_sales_invoice_email,
)


@pytest.fixture
def test_setup(db):
    """Sets up company branch, user, customer, item, and invoice."""
    Company.objects.create(pk=1, gstin="32AXDPN2087L1ZB")
    branch = Branch.objects.create(code="BR-EMAIL", name="Email Test Branch", is_active=True)
    role = Role.objects.create(name="Sales Admin", description="Sales Admin")
    user = User.objects.create(
        email="sales_email_mgr@zamirzac.com",
        name="Sales Email Mgr",
        role=role,
        branch=branch,
        is_staff=True,
        is_superuser=True,
    )
    user.set_password("Admin@123")
    user.save()

    customer = Customer.objects.create(
        code="CUST-EM-01",
        name="Kerala Educational Trust",
        email="finance@keralaedu.org",
        phone="+91 98470 12345",
        city="Kozhikode",
        state="Kerala",
        address="Mavoor Road, Calicut",
    )

    uom = UnitOfMeasure.objects.create(code="NOS", name="Numbers")
    cat = Category.objects.create(name="ID Cards", slug="id-cards")
    item = Item.objects.create(
        code="IDC-TEST",
        name="Test Student ID Card",
        category=cat,
        uom=uom,
        selling_price=Decimal("50.00"),
        default_tax_rate=Decimal("18.00"),
    )

    invoice = SalesInvoice.objects.create(
        code="INV-2026-TEST",
        customer=customer,
        branch=branch,
        invoice_date=timezone.localdate(),
        due_date=timezone.localdate(),
        status="Pending",
        taxable_amount=Decimal("500.00"),
        tax_amount=Decimal("90.00"),
        total_amount=Decimal("590.00"),
        received_amount=Decimal("0.00"),
        balance_amount=Decimal("590.00"),
    )
    SalesInvoiceLine.objects.create(
        invoice=invoice,
        item=item,
        description="Printed ID Card",
        quantity=Decimal("10.00"),
        unit_price=Decimal("50.00"),
        discount_percentage=Decimal("0.00"),
        tax_rate=Decimal("18.00"),
        tax_amount=Decimal("90.00"),
        line_total=Decimal("590.00"),
    )

    payment = CustomerPayment.objects.create(
        code="RCPT-2026-TEST",
        customer=customer,
        invoice=invoice,
        payment_date=timezone.localdate(),
        amount=Decimal("590.00"),
        payment_mode="Bank Transfer",
        reference_number="UTR987654321",
        status="Cleared",
    )

    client = APIClient()
    client.force_authenticate(user=user)

    return {
        "user": user,
        "customer": customer,
        "invoice": invoice,
        "payment": payment,
        "client": client,
    }


@pytest.mark.django_db
def test_send_sales_invoice_email_success(test_setup):
    """Verifies that invoice email is dispatched with HTML and correct subject/body."""
    mail.outbox.clear()
    inv = test_setup["invoice"]

    res = send_sales_invoice_email(inv, request_user=test_setup["user"])
    assert res["success"] is True
    assert res["recipient"] == "finance@keralaedu.org"
    assert len(mail.outbox) == 1

    msg = mail.outbox[0]
    assert inv.code in msg.subject
    assert "Tax Invoice" in msg.subject
    assert "Kerala Educational Trust" in msg.body
    assert "₹590.00" in msg.body
    # Ensure HTML alternative was attached
    assert len(msg.alternatives) == 1
    html_part, mime = msg.alternatives[0]
    assert mime == "text/html"
    assert "TAX INVOICE" in html_part
    assert "32AXDPN2087L1ZB" in html_part


@pytest.mark.django_db
def test_send_sales_invoice_email_no_customer_email(test_setup):
    """Verifies graceful handling when customer has no email address."""
    cust = test_setup["customer"]
    cust.email = ""
    cust.save()
    mail.outbox.clear()

    res = send_sales_invoice_email(test_setup["invoice"])
    assert res["success"] is False
    assert res["error"] == "CUSTOMER_NO_EMAIL"
    assert len(mail.outbox) == 0


@pytest.mark.django_db
def test_send_customer_payment_receipt_email_success(test_setup):
    """Verifies that payment receipt email is dispatched with correct details."""
    mail.outbox.clear()
    pmt = test_setup["payment"]

    res = send_customer_payment_receipt_email(pmt, request_user=test_setup["user"])
    assert res["success"] is True
    assert res["recipient"] == "finance@keralaedu.org"
    assert len(mail.outbox) == 1

    msg = mail.outbox[0]
    assert pmt.code in msg.subject
    assert "Payment Receipt" in msg.subject
    assert "₹590.00" in msg.body
    assert "UTR987654321" in msg.body


@pytest.mark.django_db
def test_api_send_invoice_email_endpoint(test_setup):
    """Tests POST /api/v1/sales/invoices/{id}/send-email/ endpoint."""
    mail.outbox.clear()
    client = test_setup["client"]
    inv = test_setup["invoice"]

    # Call with override email
    url = f"/api/v1/sales/invoices/{inv.id}/send-email/"
    response = client.post(url, {"email": "custom.recipient@example.com"}, format="json")
    assert response.status_code == status.HTTP_200_OK
    assert response.data["success"] is True
    assert response.data["recipient"] == "custom.recipient@example.com"
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_api_send_payment_receipt_endpoint(test_setup):
    """Tests POST /api/v1/sales/payments/{id}/send-receipt/ endpoint."""
    mail.outbox.clear()
    client = test_setup["client"]
    pmt = test_setup["payment"]

    url = f"/api/v1/sales/payments/{pmt.id}/send-receipt/"
    response = client.post(url, {}, format="json")
    assert response.status_code == status.HTTP_200_OK
    assert response.data["success"] is True
    assert response.data["recipient"] == "finance@keralaedu.org"
    assert len(mail.outbox) == 1
