"""
Tests for Purchase Returns: return quantity limits, document linking, and status reservation rules.
"""

from decimal import Decimal
import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Role, User
from apps.parties.models import Supplier
from apps.purchases.models import (
    PurchaseBill,
    PurchaseBillLine,
    PurchaseReturn,
    PurchaseReturnLine,
)


@pytest.mark.django_db
class TestPurchaseReturns:
    """Test suite for Purchase Returns and returnable quantity enforcement."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        self.purchase_manager_role = Role.objects.create(
            name="Purchase Manager",
            matrix={
                "Purchase": {"View": True, "Create": True, "Edit": True, "Delete": True}
            },
        )
        self.purchase_user = User.objects.create_user(
            email="manager@zamirzac.com",
            name="Purchase Manager",
            password="Password123!",
            role=self.purchase_manager_role,
        )

        self.supplier = Supplier.objects.create(
            code="SUP-201", name="Apex Materials", state="Kerala", state_code="32"
        )

        cat = Category.objects.create(name="Films", slug="films")
        uom = UnitOfMeasure.objects.create(code="Nos", name="Numbers")

        self.item1 = Item.objects.create(
            code="RM-01",
            name="Card Blank",
            item_type="Raw Material",
            category=cat,
            uom=uom,
            purchase_price=Decimal("10.00"),
        )
        self.item_unbilled = Item.objects.create(
            code="RM-OTHER",
            name="Other Item",
            item_type="Raw Material",
            category=cat,
            uom=uom,
            purchase_price=Decimal("50.00"),
        )

        # Create confirmed bill with 100 units of item1
        self.bill = PurchaseBill.objects.create(
            code="BILL-100",
            supplier=self.supplier,
            bill_date="2026-10-10",
            stage="Confirmed",
        )
        PurchaseBillLine.objects.create(
            bill=self.bill,
            item=self.item1,
            quantity=Decimal("100.0000"),
            unit_price=Decimal("10.00"),
            tax_rate=Decimal("18.00"),
            taxable_amount=Decimal("1000.00"),
            tax_amount=Decimal("180.00"),
            line_total=Decimal("1180.00"),
        )
        self.bill.recalculate_totals()
        self.bill.save()

        # Draft bill
        self.draft_bill = PurchaseBill.objects.create(
            code="BILL-DRAFT",
            supplier=self.supplier,
            bill_date="2026-10-10",
            stage="Draft",
        )
        PurchaseBillLine.objects.create(
            bill=self.draft_bill,
            item=self.item1,
            quantity=Decimal("50.0000"),
            unit_price=Decimal("10.00"),
        )

        self.return_list_url = reverse("purchase-return-list")

    def test_return_against_confirmed_bill_success(self):
        """Creates purchase return with valid quantity and checks sequential PR-0001 code."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "bill": self.bill.id,
            "return_date": "2026-10-12",
            "reason": "Damaged edges",
            "lines": [
                {
                    "item": self.item1.id,
                    "quantity": "25.0000",
                    "unit_price": "10.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.return_list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["code"] == "PR-0001"
        assert Decimal(data["total_amount"]) == Decimal("295.00")  # 250 + 18% tax

    def test_return_against_draft_bill_rejected(self):
        """Returns cannot be raised against Draft bills."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "bill": self.draft_bill.id,
            "return_date": "2026-10-12",
            "reason": "Damaged in transit",
            "lines": [
                {"item": self.item1.id, "quantity": "10.0000", "unit_price": "10.00"}
            ],
        }
        response = self.api_client.post(self.return_list_url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "bill" in str(data)

    def test_return_unbilled_item_rejected(self):
        """Returning an item that was never billed on this invoice is rejected."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "bill": self.bill.id,
            "return_date": "2026-10-12",
            "reason": "Wrong item shipped",
            "lines": [
                {
                    "item": self.item_unbilled.id,
                    "quantity": "5.0000",
                    "unit_price": "50.00",
                }
            ],
        }
        response = self.api_client.post(self.return_list_url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "lines" in str(data)

    def test_return_quantity_cannot_exceed_billed_quantity(self):
        """Returning 105 units when only 100 were billed is rejected."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "bill": self.bill.id,
            "return_date": "2026-10-12",
            "reason": "Excess return attempt",
            "lines": [
                {"item": self.item1.id, "quantity": "105.0000", "unit_price": "10.00"}
            ],
        }
        response = self.api_client.post(self.return_list_url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "exceeds remaining returnable quantity" in str(data)

    def test_multiple_returns_cumulative_ceiling(self):
        """
        Original billed: 100
        Return 1: 60 units (Approved) -> Remaining: 40
        Return 2: 30 units (Pending) -> Remaining: 10
        Return 3: 20 units -> Rejected (exceeds remaining 10)!
        """
        # Return 1: 60 units
        r1 = PurchaseReturn.objects.create(
            code="PR-PREV-01",
            bill=self.bill,
            return_date="2026-10-11",
            status="Approved",
        )
        PurchaseReturnLine.objects.create(
            return_order=r1,
            item=self.item1,
            quantity=Decimal("60.0000"),
            unit_price=Decimal("10.00"),
        )

        # Return 2: 30 units via API
        self.api_client.force_authenticate(user=self.purchase_user)
        p2 = {
            "bill": self.bill.id,
            "return_date": "2026-10-12",
            "reason": "Second defect batch",
            "lines": [
                {"item": self.item1.id, "quantity": "30.0000", "unit_price": "10.00"}
            ],
        }
        res2 = self.api_client.post(self.return_list_url, p2, format="json")
        assert res2.status_code == status.HTTP_201_CREATED

        # Return 3: Attempt 20 units when only 10 remain
        p3 = {
            "bill": self.bill.id,
            "return_date": "2026-10-12",
            "reason": "Third defect batch",
            "lines": [
                {"item": self.item1.id, "quantity": "20.0000", "unit_price": "10.00"}
            ],
        }
        res3 = self.api_client.post(self.return_list_url, p3, format="json")
        assert res3.status_code == status.HTTP_400_BAD_REQUEST
        data3 = res3.json()
        assert "exceeds remaining returnable quantity" in str(data3)

    def test_return_alphanumeric_code_lookup(self):
        """Tests lookup of Purchase Return by alphanumeric code (e.g. PR-ALPHA)."""
        ret = PurchaseReturn.objects.create(
            code="PR-ALPHA",
            bill=self.bill,
            return_date="2026-10-12",
            reason="Sample return",
            status="Pending",
        )
        self.api_client.force_authenticate(user=self.purchase_user)
        detail_url = f"/api/v1/purchases/returns/{ret.code}/"
        res = self.api_client.get(detail_url)
        assert res.status_code == status.HTTP_200_OK
        assert res.json()["code"] == "PR-ALPHA"
