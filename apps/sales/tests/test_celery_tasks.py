"""
Tests for Celery asynchronous background tasks and automated scheduler execution.
Validates Celery worker task execution, overdue reminders scheduling, and error handling.
"""

from decimal import Decimal
import pytest
from django.core import mail
from apps.parties.models import Customer, Supplier
from apps.purchases.models import PurchaseBill, PurchaseOrder
from apps.purchases.tasks import (
    async_send_bill_remittance_email,
    async_send_purchase_order_email,
)
from apps.sales.models import CustomerPayment, SalesInvoice
from apps.sales.tasks import (
    async_send_payment_receipt_email,
    async_send_sales_invoice_email,
    dispatch_overdue_payment_reminders,
)


@pytest.mark.django_db
def test_dispatch_overdue_payment_reminders_task(settings):
    settings.TEST_EMAIL_RECIPIENT = "test-recipient@example.com"
    customer = Customer.objects.create(
        name="Carmel Academy",
        code="CUS-CARM",
        email="bursar@carmelacademy.edu",
    )
    # Create an overdue invoice
    SalesInvoice.objects.create(
        code="INV-TASK-01",
        customer=customer,
        invoice_date="2026-09-01",
        due_date="2026-09-15",
        total_amount=Decimal("35000.00"),
        received_amount=Decimal("10000.00"),
        balance_amount=Decimal("25000.00"),
        status="Overdue",
    )

    # Execute Celery task synchronously
    result = dispatch_overdue_payment_reminders.delay(min_balance=1.00)
    assert result.successful()
    data = result.get()
    assert data["total_eligible"] >= 1
    assert data["sent_count"] >= 1
    assert len(mail.outbox) >= 1


@pytest.mark.django_db
def test_async_send_sales_invoice_email_task(settings):
    settings.TEST_EMAIL_RECIPIENT = "test-recipient@example.com"
    customer = Customer.objects.create(
        name="St. Marys Higher Secondary",
        code="CUS-SM",
        email="accounts@stmarys.org",
    )
    invoice = SalesInvoice.objects.create(
        code="INV-ASYNC-02",
        customer=customer,
        invoice_date="2026-10-10",
        total_amount=Decimal("18000.00"),
        received_amount=Decimal("0.00"),
        balance_amount=Decimal("18000.00"),
        status="Pending",
    )

    result = async_send_sales_invoice_email.delay(invoice.id)
    assert result.successful()
    data = result.get()
    assert data["success"] is True
    assert "accounts@stmarys.org" in data["recipient"]


@pytest.mark.django_db
def test_async_send_payment_receipt_email_task(settings):
    settings.TEST_EMAIL_RECIPIENT = "test-recipient@example.com"
    customer = Customer.objects.create(
        name="Little Flower Convent",
        code="CUS-LF",
        email="office@littleflower.edu",
    )
    payment = CustomerPayment.objects.create(
        code="REC-ASYNC-03",
        customer=customer,
        payment_date="2026-10-12",
        amount=Decimal("5000.00"),
        payment_mode="NEFT",
        reference_number="UTR-00998811",
    )

    result = async_send_payment_receipt_email.delay(payment.id)
    assert result.successful()
    data = result.get()
    assert data["success"] is True


@pytest.mark.django_db
def test_async_send_purchase_order_email_task(settings):
    settings.TEST_EMAIL_RECIPIENT = "test-recipient@example.com"
    supplier = Supplier.objects.create(
        name="National Cards Hub",
        code="SUP-NCH",
        email="orders@nationalcards.com",
    )
    order = PurchaseOrder.objects.create(
        code="PO-ASYNC-04",
        supplier=supplier,
        order_date="2026-10-14",
    )

    result = async_send_purchase_order_email.delay(order.id)
    assert result.successful()
    data = result.get()
    assert data["success"] is True


@pytest.mark.django_db
def test_async_send_bill_remittance_email_task(settings):
    settings.TEST_EMAIL_RECIPIENT = "test-recipient@example.com"
    supplier = Supplier.objects.create(
        name="Kerala Ribbon World",
        code="SUP-KRW",
        email="billing@keralaribbon.com",
    )
    bill = PurchaseBill.objects.create(
        code="BILL-ASYNC-05",
        supplier=supplier,
        bill_date="2026-10-11",
        total_amount=Decimal("8000.00"),
        paid_amount=Decimal("8000.00"),
        balance_amount=Decimal("0.00"),
        payment_status="Paid",
    )

    result = async_send_bill_remittance_email.delay(bill.id, {"amount": "8000.00", "mode": "UPI", "ref": "zamirzac@upi"})
    assert result.successful()
    data = result.get()
    assert data["success"] is True


@pytest.mark.django_db
def test_async_task_missing_records_graceful_handling():
    # Non-existent invoice
    res_inv = async_send_sales_invoice_email.delay(999999)
    assert res_inv.get()["success"] is False
    assert res_inv.get()["error"] == "INVOICE_NOT_FOUND"

    # Non-existent purchase order
    res_po = async_send_purchase_order_email.delay(999999)
    assert res_po.get()["success"] is False
    assert res_po.get()["error"] == "ORDER_NOT_FOUND"
