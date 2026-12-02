"""
Tests for Customer Payments, Credit Notes, and Sales Attachments.
Verifies auto-coding, CRUD operations, relationships, and Sales RBAC.
"""

from decimal import Decimal
import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import Role, User
from apps.parties.models import Customer
from apps.sales.models import SalesInvoice


@pytest.mark.django_db
class TestSalesAncillary:
    """Test suite for Customer Payments, Credit Notes, and Attachments."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        self.sales_manager_role = Role.objects.create(
            name="Sales Manager Ancillary",
            matrix={
                "Sales": {"View": True, "Create": True, "Edit": True, "Delete": True}
            },
        )
        self.sales_user = User.objects.create_user(
            email="salesmgr_ancillary@zamirzac.com",
            name="Sales Manager",
            password="Password123!",
            role=self.sales_manager_role,
        )

        self.customer = Customer.objects.create(
            code="CUST-ANC-01",
            name="Apex Infotech",
            state="Kerala",
            state_code="32",
        )

        self.invoice = SalesInvoice.objects.create(
            code="INV-ANC-001",
            customer=self.customer,
            invoice_date="2026-10-12",
            total_amount=Decimal("15000.00"),
            balance_amount=Decimal("15000.00"),
        )

    def test_create_customer_payment_auto_codes(self):
        """Creates payment receipt, verifies RCPT-0001 code."""
        self.api_client.force_authenticate(user=self.sales_user)
        url = reverse("sales-payment-list")
        payload = {
            "customer": self.customer.id,
            "invoice": self.invoice.id,
            "payment_date": "2026-10-13",
            "amount": "5000.00",
            "payment_mode": "NEFT",
            "reference_number": "UTR123456789",
            "status": "Cleared",
        }
        res = self.api_client.post(url, payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        data = res.json()
        assert data["code"] == "RCPT-0001"
        assert Decimal(data["amount"]) == Decimal("5000.00")
        assert data["customer_name"] == "Apex Infotech"
        assert data["invoice_code"] == "INV-ANC-001"

    def test_create_credit_note_auto_codes(self):
        """Creates credit note, verifies CN-0001 code."""
        self.api_client.force_authenticate(user=self.sales_user)
        url = reverse("sales-credit-note-list")
        payload = {
            "customer": self.customer.id,
            "invoice": self.invoice.id,
            "note_date": "2026-10-13",
            "amount": "1200.00",
            "adjusted_amount": "0.00",
            "status": "Pending",
            "reason": "Damaged goods reimbursement",
        }
        res = self.api_client.post(url, payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        data = res.json()
        assert data["code"] == "CN-0001"
        assert Decimal(data["amount"]) == Decimal("1200.00")
        assert data["reason"] == "Damaged goods reimbursement"

    def test_create_sales_attachment_auto_codes(self):
        """Creates sales attachment reference, verifies ATT-0001 code."""
        self.api_client.force_authenticate(user=self.sales_user)
        url = reverse("sales-attachment-list")
        payload = {
            "name": "Signed_Delivery_Challan.pdf",
            "file_type": "PDF",
            "file_size": "2.4 MB",
            "category": "POD",
            "customer": self.customer.id,
            "invoice": self.invoice.id,
            "record_ref": "INV-ANC-001",
            "uploaded_by": "Fadi",
        }
        res = self.api_client.post(url, payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        data = res.json()
        assert data["code"] == "ATT-0001"
        assert data["category"] == "POD"
        assert data["record_ref"] == "INV-ANC-001"

    def test_customer_payment_overpayment_rejected(self):
        """Verifies payments exceeding invoice balance are rejected with HTTP 400."""
        self.api_client.force_authenticate(user=self.sales_user)
        url = reverse("sales-payment-list")
        payload = {
            "customer": self.customer.id,
            "invoice": self.invoice.id,
            "payment_date": "2026-10-13",
            "amount": "20000.00",  # Exceeds 15000.00 balance
            "payment_mode": "NEFT",
            "reference_number": "UTR999999",
            "status": "Cleared",
        }
        res = self.api_client.post(url, payload, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        data = res.json()
        assert "amount" in data.get("error", {}).get("details", data)

    def test_customer_payment_zero_or_negative_rejected(self):
        """Verifies zero or negative payment amounts are rejected with HTTP 400."""
        self.api_client.force_authenticate(user=self.sales_user)
        url = reverse("sales-payment-list")
        payload = {
            "customer": self.customer.id,
            "invoice": self.invoice.id,
            "payment_date": "2026-10-13",
            "amount": "0.00",
            "payment_mode": "Cash",
            "status": "Cleared",
        }
        res = self.api_client.post(url, payload, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        data = res.json()
        assert "amount" in data.get("error", {}).get("details", data)

    def test_payment_and_credit_note_dual_code_lookup(self):
        """Verifies payments and credit notes can be retrieved by their human alphanumeric code."""
        self.api_client.force_authenticate(user=self.sales_user)

        # Create payment
        pay_res = self.api_client.post(
            reverse("sales-payment-list"),
            {
                "customer": self.customer.id,
                "invoice": self.invoice.id,
                "payment_date": "2026-10-13",
                "amount": "3000.00",
                "payment_mode": "UPI",
                "status": "Cleared",
            },
            format="json",
        )
        assert pay_res.status_code == status.HTTP_201_CREATED
        pay_code = pay_res.json()["code"]

        # Fetch payment by code
        get_pay = self.api_client.get(f"/api/v1/sales/payments/{pay_code}/")
        assert get_pay.status_code == status.HTTP_200_OK
        assert get_pay.json()["code"] == pay_code

        # Create credit note
        cn_res = self.api_client.post(
            reverse("sales-credit-note-list"),
            {
                "customer": self.customer.id,
                "invoice": self.invoice.id,
                "note_date": "2026-10-13",
                "amount": "500.00",
                "status": "Pending",
            },
            format="json",
        )
        assert cn_res.status_code == status.HTTP_201_CREATED
        cn_code = cn_res.json()["code"]

        # Fetch credit note by code
        get_cn = self.api_client.get(f"/api/v1/sales/credit-notes/{cn_code}/")
        assert get_cn.status_code == status.HTTP_200_OK
        assert get_cn.json()["code"] == cn_code
