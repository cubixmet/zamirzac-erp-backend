"""
Tests for Sales Orders: code generation, relationships, and Sales RBAC.
"""

from decimal import Decimal
import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Role, User
from apps.parties.models import Customer
from apps.sales.models import SalesOrder


@pytest.mark.django_db
class TestSalesOrders:
    """Test suite for Sales Orders."""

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
            email="salesmgr@zamirzac.com",
            name="Sales Manager",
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
            email="salesviewer@zamirzac.com",
            name="Viewer",
            password="Password123!",
            role=self.viewer_role,
        )

        self.customer = Customer.objects.create(
            code="CUS-01",
            name="St. Thomas School",
            state="Kerala",
            state_code="32",
        )

        cat = Category.objects.create(name="Badges", slug="badges")
        uom = UnitOfMeasure.objects.create(code="Nos", name="Numbers")
        self.item_badge = Item.objects.create(
            code="FG-BDG-01",
            name="Employee Name Badge",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("80.00"),
        )

        self.list_url = reverse("sales-order-list")

    def test_create_sales_order_auto_codes_and_calculates_totals(self):
        """Creates sales order, verifies sequential SO-0001 code and correct totals."""
        self.api_client.force_authenticate(user=self.sales_user)
        payload = {
            "customer": self.customer.id,
            "order_date": "2026-10-12",
            "delivery_date": "2026-10-20",
            "status": "Confirmed",
            "lines": [
                {
                    "item": self.item_badge.id,
                    "quantity": "100.0000",
                    "unit_price": "80.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        assert data["code"] == "SO-0001"
        assert Decimal(data["gross_amount"]) == Decimal("8000.00")
        assert Decimal(data["tax_amount"]) == Decimal("1440.00")
        assert Decimal(data["total_amount"]) == Decimal("9440.00")
        assert SalesOrder.objects.filter(code="SO-0001").exists()

    def test_viewer_cannot_create_sales_order(self):
        """User with only View permission is blocked from creating sales orders (403 Forbidden)."""
        self.api_client.force_authenticate(user=self.viewer_user)
        payload = {
            "customer": self.customer.id,
            "order_date": "2026-10-12",
            "lines": [
                {
                    "item": self.item_badge.id,
                    "quantity": "1.0000",
                    "unit_price": "80.00",
                }
            ],
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN
