"""
Tests for Sales Invoices: calculations, balances, overpayment protection, and Sales RBAC.
"""

from decimal import Decimal
import pytest
from django.db.models import ProtectedError
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Role, User
from apps.parties.models import Customer
from apps.sales.models import SalesInvoice


@pytest.mark.django_db
class TestSalesInvoices:
    """Test suite for Sales Invoices."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        self.sales_manager_role = Role.objects.create(
            name="Sales Manager",
            matrix={
                "Sales": {"View": True, "Create": True, "Edit": True, "Delete": True}
            },
        )
        self.sales_user = User.objects.create_user(
            email="salesboss@zamirzac.com",
            name="Sales Officer",
            password="Password123!",
            role=self.sales_manager_role,
        )

        self.viewer_role = Role.objects.create(
            name="Sales Viewer",
            matrix={
                "Sales": {
                    "View": True,
                    "Create": False,
                    "Edit": False,
                    "Delete": False,
                }
            },
        )
        self.viewer_user = User.objects.create_user(
            email="salesviewer2@zamirzac.com",
            name="Viewer",
            password="Password123!",
            role=self.viewer_role,
        )

        self.customer = Customer.objects.create(
            code="CUS-INV-01",
            name="MES HSS Ponnani",
            state="Kerala",
            state_code="32",
        )

        cat = Category.objects.create(name="Lanyards", slug="lanyards")
        uom = UnitOfMeasure.objects.create(code="Nos", name="Numbers")
        self.item_lanyard = Item.objects.create(
            code="FG-LAN-01",
            name="Satin Lanyard Printed",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("25.00"),
            default_tax_rate=Decimal("12.00"),
        )

        self.invoice_list_url = reverse("sales-invoice-list")

    def test_create_invoice_auto_codes_and_calculates_balance(self):
        """Creates invoice, verifies INV-0001 code and balance calculation."""
        self.api_client.force_authenticate(user=self.sales_user)
        payload = {
            "customer": self.customer.id,
            "invoice_date": "2026-10-12",
            "due_date": "2026-11-12",
            "received_amount": "500.00",
            "lines": [
                {
                    "item": self.item_lanyard.id,
                    "quantity": "100.0000",
                    "unit_price": "20.00",
                    "discount_percentage": "0.00",
                    "tax_rate": "12.00",
                }
            ],
        }
        # Gross = 2000, Tax = 240, Total = 2240, Received = 500, Balance = 1740, Status = Partial
        response = self.api_client.post(self.invoice_list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        assert data["code"] == "INV-OCT-2026-0001"
        assert Decimal(data["total_amount"]) == Decimal("2240.00")
        assert Decimal(data["received_amount"]) == Decimal("500.00")
        assert Decimal(data["balance_amount"]) == Decimal("1740.00")
        assert data["status"] == "Partial"

    def test_overpayment_rejected(self):
        """Received amount exceeding total invoice amount is rejected."""
        self.api_client.force_authenticate(user=self.sales_user)
        payload = {
            "customer": self.customer.id,
            "invoice_date": "2026-10-12",
            "received_amount": "5000.00",  # exceeds total 1120
            "lines": [
                {
                    "item": self.item_lanyard.id,
                    "quantity": "50.0000",
                    "unit_price": "20.00",
                    "tax_rate": "12.00",
                }
            ],
        }
        response = self.api_client.post(self.invoice_list_url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "received_amount" in str(data)

    def test_protected_customer_deletion_integrity(self):
        """Customer cannot be deleted while referenced by active invoices (PROTECT rule)."""
        SalesInvoice.objects.create(
            code="INV-PROTECT",
            customer=self.customer,
            invoice_date="2026-10-12",
            total_amount=Decimal("100.00"),
        )
        with pytest.raises(ProtectedError):
            self.customer.delete()

    def test_viewer_cannot_update_invoice(self):
        """Viewer is blocked from modifying an invoice (403 Forbidden)."""
        inv = SalesInvoice.objects.create(
            code="INV-VIEW-ONLY",
            customer=self.customer,
            invoice_date="2026-10-12",
            total_amount=Decimal("100.00"),
        )
        self.api_client.force_authenticate(user=self.viewer_user)
        detail_url = reverse("sales-invoice-detail", kwargs={"pk": inv.pk})
        response = self.api_client.patch(
            detail_url, {"notes": "Unauthorized note"}, format="json"
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
