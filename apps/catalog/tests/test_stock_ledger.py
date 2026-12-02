"""
Tests for authoritative persistent inventory ledger (StockMovement, WarehouseStock)
and atomic service validation routines.
"""

from decimal import Decimal
import pytest
from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure, WarehouseStock
from apps.catalog.services import record_stock_movement
from apps.core.models import Branch, Role, User


@pytest.mark.django_db
class TestStockLedger:
    """Suite testing stock movements, warehouse balance calculation, and concurrency protection."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        self.inventory_role = Role.objects.create(
            name="Inventory Controller",
            matrix={
                "Inventory": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                }
            },
        )
        self.inventory_user = User.objects.create_user(
            email="inv.controller@zamirzac.com",
            name="Controller User",
            password="Password123!",
            role=self.inventory_role,
        )

        self.viewer_role = Role.objects.create(
            name="Auditor",
            matrix={
                "Inventory": {
                    "View": True,
                    "Create": False,
                    "Edit": False,
                    "Delete": False,
                }
            },
        )
        self.viewer_user = User.objects.create_user(
            email="auditor@zamirzac.com",
            name="Auditor User",
            password="Password123!",
            role=self.viewer_role,
        )

        self.branch_klm = Branch.objects.create(
            code="KLM",
            name="Kalamassery Central Warehouse",
            branch_type="MANUFACTURING",
        )
        self.branch_clt = Branch.objects.create(
            code="CLT",
            name="Calicut Depot",
            branch_type="DEPOT",
        )

        self.category = Category.objects.create(
            name="PVC Materials",
            slug="pvc-materials",
        )
        self.uom = UnitOfMeasure.objects.create(code="Sheet", name="Sheet of PVC")

        self.item = Item.objects.create(
            code="RM-PVC-A4",
            name="White PVC Card Core Sheet",
            item_type="Raw Material",
            category=self.category,
            uom=self.uom,
            purchase_price=Decimal("45.00"),
            min_stock_alert=Decimal("50.00"),
        )

    def test_record_stock_movement_in_updates_warehouse_stock(self):
        """Posting an incoming movement creates movement and updates on-hand balance."""
        movement = record_stock_movement(
            item=self.item,
            branch=self.branch_klm,
            movement_type="Stock Adjustment",
            direction="IN",
            quantity=Decimal("100.0000"),
            unit_cost=Decimal("45.00"),
            reference_document="ADJ-INIT-01",
            notes="Opening physical count verified",
            user=self.inventory_user,
        )

        assert movement.pk is not None
        assert movement.quantity == Decimal("100.0000")
        assert movement.direction == "IN"

        stock = WarehouseStock.objects.get(item=self.item, branch=self.branch_klm)
        assert stock.quantity == Decimal("100.0000")
        assert stock.last_movement_at is not None

        # Verify CLT warehouse has zero stock
        assert not WarehouseStock.objects.filter(item=self.item, branch=self.branch_clt).exists()

    def test_record_stock_movement_out_deducts_balance(self):
        """Posting an outgoing movement safely deducts from on-hand stock."""
        # Add 50 sheets
        record_stock_movement(
            item=self.item,
            branch=self.branch_klm,
            movement_type="Purchase Receipt",
            direction="IN",
            quantity=Decimal("50.0000"),
            reference_document="GRN-001",
        )

        # Issue 20 sheets
        out_movement = record_stock_movement(
            item=self.item,
            branch=self.branch_klm,
            movement_type="Production Issue",
            direction="OUT",
            quantity=Decimal("20.0000"),
            reference_document="PRD-0001",
        )

        assert out_movement.direction == "OUT"
        stock = WarehouseStock.objects.get(item=self.item, branch=self.branch_klm)
        assert stock.quantity == Decimal("30.0000")

    def test_prohibit_negative_stock(self):
        """Attempting to issue more than on-hand stock raises ValidationError and leaves balance unchanged."""
        record_stock_movement(
            item=self.item,
            branch=self.branch_klm,
            movement_type="Stock Adjustment",
            direction="IN",
            quantity=Decimal("15.0000"),
            reference_document="ADJ-002",
        )

        # Attempt to issue 25 when only 15 exist
        with pytest.raises(ValidationError) as exc_info:
            record_stock_movement(
                item=self.item,
                branch=self.branch_klm,
                movement_type="Production Issue",
                direction="OUT",
                quantity=Decimal("25.0000"),
                reference_document="PRD-0002",
            )

        assert "Insufficient stock" in str(exc_info.value)
        stock = WarehouseStock.objects.get(item=self.item, branch=self.branch_klm)
        assert stock.quantity == Decimal("15.0000")

    def test_idempotent_duplicate_posting_protection(self):
        """Duplicate request with same reference_document and type does not double-post."""
        m1 = record_stock_movement(
            item=self.item,
            branch=self.branch_klm,
            movement_type="Stock Adjustment",
            direction="IN",
            quantity=Decimal("40.0000"),
            reference_document="ADJ-RETRY-01",
        )

        m2 = record_stock_movement(
            item=self.item,
            branch=self.branch_klm,
            movement_type="Stock Adjustment",
            direction="IN",
            quantity=Decimal("40.0000"),
            reference_document="ADJ-RETRY-01",
        )

        assert m1.pk == m2.pk
        stock = WarehouseStock.objects.get(item=self.item, branch=self.branch_klm)
        assert stock.quantity == Decimal("40.0000")

    def test_warehouse_stock_api_query(self):
        """Test GET /api/v1/catalog/stock/."""
        record_stock_movement(
            item=self.item,
            branch=self.branch_klm,
            movement_type="Stock Adjustment",
            direction="IN",
            quantity=Decimal("80.0000"),
            reference_document="ADJ-API-01",
        )

        self.api_client.force_authenticate(user=self.inventory_user)
        resp = self.api_client.get("/api/v1/catalog/stock/")
        assert resp.status_code == status.HTTP_200_OK

        results = resp.data.get("results", resp.data)
        assert len(results) == 1
        record = results[0]
        assert record["item_code"] == "RM-PVC-A4"
        assert record["branch_code"] == "KLM"
        assert Decimal(str(record["quantity"])) == Decimal("80.0000")

    def test_stock_movement_api_post_adjustment(self):
        """Test POST /api/v1/catalog/movements/ to create an approved adjustment."""
        self.api_client.force_authenticate(user=self.inventory_user)
        payload = {
            "item": self.item.code,
            "branch": self.branch_klm.code,
            "movement_type": "Stock Adjustment",
            "change_quantity": "50.0000",
            "reference_document": "ADJ-POST-01",
            "notes": "Verified annual stocktake",
        }
        resp = self.api_client.post("/api/v1/catalog/movements/", payload, format="json")
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.data["direction"] == "IN"
        assert Decimal(resp.data["quantity"]) == Decimal("50.0000")
        assert resp.data["signed_quantity"] == "+50.0000"

        # Verify balance updated in database
        stock = WarehouseStock.objects.get(item=self.item, branch=self.branch_klm)
        assert stock.quantity == Decimal("50.0000")

    def test_negative_adjustment_rejected_when_stock_insufficient(self):
        """Test POST /api/v1/catalog/movements/ rejecting negative adjustment exceeding on-hand stock."""
        self.api_client.force_authenticate(user=self.inventory_user)
        payload = {
            "item": self.item.code,
            "branch": self.branch_klm.code,
            "movement_type": "Stock Adjustment",
            "change_quantity": "-10.0000",
            "reference_document": "ADJ-FAIL-01",
            "notes": "Reduce without prior stock",
        }
        resp = self.api_client.post("/api/v1/catalog/movements/", payload, format="json")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_viewer_cannot_post_stock_adjustment(self):
        """Users without Create permissions in Inventory are forbidden from posting movements."""
        self.api_client.force_authenticate(user=self.viewer_user)
        payload = {
            "item": self.item.code,
            "branch": self.branch_klm.code,
            "movement_type": "Stock Adjustment",
            "change_quantity": "10.0000",
        }
        resp = self.api_client.post("/api/v1/catalog/movements/", payload, format="json")
        assert resp.status_code == status.HTTP_403_FORBIDDEN
