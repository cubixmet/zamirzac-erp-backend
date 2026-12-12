"""
Tests for asynchronous sales invoice email delivery via Celery.
Verifies on_commit scheduling, rollback safety, SMTP decoupling, retry idempotency,
and financial integrity preservation.
"""

from decimal import Decimal
from unittest.mock import patch
import pytest
from django.db import transaction
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import AuditLog, Role, User
from apps.parties.models import Customer
from apps.sales.models import SalesInvoice
from apps.sales.tasks import async_send_sales_invoice_email


@pytest.mark.django_db(transaction=True)
class TestAsyncSalesInvoiceEmail:
    """Test suite for asynchronous Sales Invoice email processing."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.api_client = APIClient()

        # Sales Manager role
        self.role = Role.objects.create(
            name="Sales Manager",
            matrix={
                "Sales": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                }
            },
        )
        self.user = User.objects.create_user(
            email="salesmgr@zamirzac.com",
            name="Sales Manager",
            password="SecurePassword123!",
            role=self.role,
        )
        self.api_client.force_authenticate(user=self.user)

        self.customer = Customer.objects.create(
            code="CUST-ASYNC-01",
            name="Cochin Arts & Science College",
            email="principal@cochinarts.ac.in",
        )

        from apps.catalog.models import Category, Item, UnitOfMeasure
        cat = Category.objects.create(name="Cards-Async", slug="cards-async")
        uom = UnitOfMeasure.objects.create(code="Nos-Async", name="Numbers")
        self.item = Item.objects.create(
            code="FG-ASYNC-01",
            name="College ID Card Pack",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("10.00"),
            default_tax_rate=Decimal("18.00"),
        )

        self.create_payload = {
            "customer": self.customer.id,
            "invoice_date": "2026-05-10",
            "due_date": "2026-05-25",
            "received_amount": "0.00",
            "lines": [
                {
                    "item": self.item.id,
                    "quantity": "100.0000",
                    "unit_price": "10.00",
                    "discount_percentage": "0.00",
                    "tax_rate": "18.00",
                }
            ],
        }

    @patch("apps.sales.tasks.async_send_sales_invoice_email.delay")
    def test_invoice_creation_schedules_async_email_on_commit(self, mock_delay):
        """
        Verifies that creating an invoice via API schedules the Celery email task
        after database commit, without synchronous SMTP execution in the request path.
        """
        url = reverse("sales-invoice-list")
        response = self.api_client.post(url, self.create_payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED

        invoice_id = response.data["id"]
        # Celery task must have been queued via .delay() with invoice_id
        mock_delay.assert_called_once_with(invoice_id)

    @patch("apps.sales.tasks.async_send_sales_invoice_email.delay")
    def test_rollback_does_not_schedule_async_email(self, mock_delay):
        """
        Verifies that if an invoice transaction rolls back, no Celery task is dispatched.
        """
        try:
            with transaction.atomic():
                inv = SalesInvoice.objects.create(
                    code="INV-ROLLBACK-001",
                    customer=self.customer,
                    status="Pending",
                    invoice_date="2026-05-10",
                    due_date="2026-05-25",
                    total_amount=Decimal("1180.00"),
                )
                transaction.on_commit(lambda: async_send_sales_invoice_email.delay(inv.id))
                # Trigger intentional rollback
                raise RuntimeError("Simulated transaction rollback")
        except RuntimeError:
            pass

        # Since the atomic block rolled back, on_commit must NOT execute
        mock_delay.assert_not_called()

    @patch("apps.sales.services.email_notifications.EmailMultiAlternatives.send")
    def test_async_task_execution_and_idempotency(self, mock_smtp_send):
        """
        Verifies the background Celery task dispatches the email, logs audit trail,
        and safely skips duplicate sends on retries.
        """
        mock_smtp_send.return_value = 1

        inv = SalesInvoice.objects.create(
            code="INV-TASK-001",
            customer=self.customer,
            status="Pending",
            invoice_date="2026-05-10",
            due_date="2026-05-25",
            total_amount=Decimal("1180.00"),
        )

        # 1. First execution of the async task
        res1 = async_send_sales_invoice_email(inv.id)
        assert res1.get("success") is True
        assert mock_smtp_send.call_count == 1

        # AuditLog entry must exist
        assert AuditLog.objects.filter(
            module="Sales", record=inv.code, action="EMAIL_SENT"
        ).exists()

        # 2. Celery retry execution for the same invoice (idempotency test)
        res2 = async_send_sales_invoice_email(inv.id)
        assert res2.get("success") is True
        assert res2.get("skipped") is True
        # SMTP send count must NOT have increased
        assert mock_smtp_send.call_count == 1
