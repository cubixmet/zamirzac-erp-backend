"""
Tests for Sales Returns: return limits, document verification, and status reservation rules.
"""

from decimal import Decimal
import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Role, User
from apps.parties.models import Customer
from apps.sales.models import (
    SalesInvoice,
    SalesInvoiceLine,
    SalesReturn,
    SalesReturnLine,
)


@pytest.mark.django_db
class TestSalesReturns:
    """Test suite for Sales Returns."""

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
            email="manager@zamirzac.com",
            name="Sales Manager",
            password="Password123!",
            role=self.sales_manager_role,
        )

        self.customer = Customer.objects.create(
            code="CUS-RET-01",
            name="Bhavan's Vidya Mandir",
            state="Kerala",
            state_code="32",
        )

        cat = Category.objects.create(name="Badges", slug="badges")
        uom = UnitOfMeasure.objects.create(code="Nos", name="Numbers")
        self.item1 = Item.objects.create(
            code="FG-BADGE-01",
            name="Card Badge",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("50.00"),
        )
        self.item_unbilled = Item.objects.create(
            code="FG-OTHER",
            name="Other Badge",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("100.00"),
        )

        # Create active invoice with 200 units of item1
        self.invoice = SalesInvoice.objects.create(
            code="INV-200",
            customer=self.customer,
            invoice_date="2026-10-10",
            status="Pending",
        )
        SalesInvoiceLine.objects.create(
            invoice=self.invoice,
            item=self.item1,
            quantity=Decimal("200.0000"),
            unit_price=Decimal("50.00"),
            tax_rate=Decimal("18.00"),
            taxable_amount=Decimal("10000.00"),
            tax_amount=Decimal("1800.00"),
            line_total=Decimal("11800.00"),
        )
        self.invoice.recalculate_totals()
        self.invoice.save()

        # Draft invoice
        self.draft_invoice = SalesInvoice.objects.create(
            code="INV-DRAFT",
            customer=self.customer,
            invoice_date="2026-10-10",
            status="Draft",
        )
        SalesInvoiceLine.objects.create(
            invoice=self.draft_invoice,
            item=self.item1,
            quantity=Decimal("10.0000"),
            unit_price=Decimal("50.00"),
        )

        self.return_list_url = reverse("sales-return-list")

    def test_return_against_active_invoice_success(self):
        """Creates sales return with valid quantity and checks sequential SR-0001 code."""
        self.api_client.force_authenticate(user=self.sales_user)
        payload = {
            "invoice": self.invoice.id,
            "return_date": "2026-10-12",
            "reason": "Printing defect on logo",
            "lines": [
                {
                    "item": self.item1.id,
                    "quantity": "20.0000",
                    "unit_price": "50.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.return_list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["code"] == "SR-0001"
        assert Decimal(data["total_amount"]) == Decimal("1180.00")  # 1000 + 18% tax

    def test_return_against_draft_invoice_rejected(self):
        """Returns cannot be raised against Draft invoices."""
        self.api_client.force_authenticate(user=self.sales_user)
        payload = {
            "invoice": self.draft_invoice.id,
            "return_date": "2026-10-12",
            "reason": "Defective batch",
            "lines": [
                {"item": self.item1.id, "quantity": "5.0000", "unit_price": "50.00"}
            ],
        }
        response = self.api_client.post(self.return_list_url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "invoice" in str(data)

    def test_return_unbilled_item_rejected(self):
        """Returning an item that was never invoiced on this invoice is rejected."""
        self.api_client.force_authenticate(user=self.sales_user)
        payload = {
            "invoice": self.invoice.id,
            "return_date": "2026-10-12",
            "reason": "Wrong item return",
            "lines": [
                {
                    "item": self.item_unbilled.id,
                    "quantity": "5.0000",
                    "unit_price": "100.00",
                }
            ],
        }
        response = self.api_client.post(self.return_list_url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "lines" in str(data)

    def test_return_quantity_cannot_exceed_invoiced_quantity(self):
        """Returning 205 units when only 200 were invoiced is rejected."""
        self.api_client.force_authenticate(user=self.sales_user)
        payload = {
            "invoice": self.invoice.id,
            "return_date": "2026-10-12",
            "reason": "Excess return attempt",
            "lines": [
                {"item": self.item1.id, "quantity": "205.0000", "unit_price": "50.00"}
            ],
        }
        response = self.api_client.post(self.return_list_url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "exceeds remaining returnable quantity" in str(data)

    def test_multiple_sales_returns_cumulative_ceiling(self):
        """
        Original invoiced: 200
        Return 1: 150 units (Approved) -> Remaining: 50
        Return 2: 40 units (Pending) -> Remaining: 10
        Return 3: 20 units -> Rejected (exceeds remaining 10)!
        """
        r1 = SalesReturn.objects.create(
            code="SR-PREV-01",
            invoice=self.invoice,
            return_date="2026-10-11",
            status="Approved",
        )
        SalesReturnLine.objects.create(
            return_order=r1,
            item=self.item1,
            quantity=Decimal("150.0000"),
            unit_price=Decimal("50.00"),
        )

        # Return 2: 40 units via API
        self.api_client.force_authenticate(user=self.sales_user)
        p2 = {
            "invoice": self.invoice.id,
            "return_date": "2026-10-12",
            "reason": "Damaged cards",
            "lines": [
                {"item": self.item1.id, "quantity": "40.0000", "unit_price": "50.00"}
            ],
        }
        res2 = self.api_client.post(self.return_list_url, p2, format="json")
        assert res2.status_code == status.HTTP_201_CREATED

        # Return 3: Attempt 20 units when only 10 remain
        p3 = {
            "invoice": self.invoice.id,
            "return_date": "2026-10-12",
            "reason": "Final batch",
            "lines": [
                {"item": self.item1.id, "quantity": "20.0000", "unit_price": "50.00"}
            ],
        }
        res3 = self.api_client.post(self.return_list_url, p3, format="json")
        assert res3.status_code == status.HTTP_400_BAD_REQUEST
        data3 = res3.json()
        assert "exceeds remaining returnable quantity" in str(data3)
