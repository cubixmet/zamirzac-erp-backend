"""
Tests for Item query optimization and N+1 elimination in Catalog/Inventory.
Verifies stock aggregation across multiple warehouses, latest movement timestamps,
BOM active recipe filtering, and bounded O(1) query-count scaling.
"""

from decimal import Decimal
import pytest
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import (
    BillOfMaterials,
    BOMLine,
    Category,
    Item,
    UnitOfMeasure,
    WarehouseStock,
)
from apps.catalog.serializers import ItemSerializer
from apps.core.models import Branch, Role, User
from apps.parties.models import Supplier


@pytest.mark.django_db
class TestItemQueryOptimization:
    """Test suite verifying Item query count optimization and stock calculations."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.api_client = APIClient()

        # Role with full Inventory permissions
        self.role = Role.objects.create(
            name="Inventory Lead",
            matrix={
                "Inventory": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                }
            },
        )
        self.user = User.objects.create_user(
            email="inv@zamirzac.com",
            name="Inventory Officer",
            password="SecurePassword123!",
            role=self.role,
        )
        self.api_client.force_authenticate(user=self.user)

        # Branches / Warehouses
        self.branch1 = Branch.objects.create(code="BR-CAL-OPT", name="Calicut Central")
        self.branch2 = Branch.objects.create(code="BR-COI-OPT", name="Cochin Hub")

        # Category and UOM
        self.category = Category.objects.create(name="Plastics-OPT", slug="plastics-opt")
        self.uom_pcs = UnitOfMeasure.objects.create(name="Pieces", code="PCS")
        self.uom_kg = UnitOfMeasure.objects.create(name="Kilograms", code="KG")

        # Supplier
        self.supplier = Supplier.objects.create(
            code="SUP-OPT-01",
            name="National Polymer Suppliers",
        )

        # 1. Raw Material with multiple warehouse stocks and movements
        self.raw_mat = Item.objects.create(
            code="RM-PVC-OPT",
            name="White PVC Sheet 0.76mm",
            item_type="Raw Material",
            category=self.category,
            uom=self.uom_kg,
            primary_supplier=self.supplier,
        )

        # 2. Finished Good A (Uses raw_mat in an ACTIVE BOM)
        self.finished_good_a = Item.objects.create(
            code="FG-IDC-OPT",
            name="Standard School ID Card",
            item_type="Finished Good",
            category=self.category,
            uom=self.uom_pcs,
        )

        # 3. Finished Good B (Uses raw_mat in an INACTIVE BOM)
        self.finished_good_b = Item.objects.create(
            code="FG-BADGE-OPT",
            name="Legacy Magnetic Badge",
            item_type="Finished Good",
            category=self.category,
            uom=self.uom_pcs,
        )

        # 4. Zero stock item with no movements
        self.idle_item = Item.objects.create(
            code="RM-LANYARD-OPT",
            name="Blue Satin Ribbon",
            item_type="Raw Material",
            category=self.category,
            uom=self.uom_pcs,
        )

        # Stocks for raw_mat:
        # Branch 1: 50.5 kg (movement at t1)
        # Branch 2: 25.25 kg (movement at t2 > t1)
        self.t1 = timezone.now() - timezone.timedelta(days=2)
        self.t2 = timezone.now() - timezone.timedelta(hours=1)

        WarehouseStock.objects.create(
            item=self.raw_mat,
            branch=self.branch1,
            quantity=Decimal("50.5000"),
            last_movement_at=self.t1,
        )
        WarehouseStock.objects.create(
            item=self.raw_mat,
            branch=self.branch2,
            quantity=Decimal("25.2500"),
            last_movement_at=self.t2,
        )

        # Active BOM for FG A consuming raw_mat
        self.bom_active = BillOfMaterials.objects.create(
            code="BOM-IDC-OPT",
            finished_good=self.finished_good_a,
            version="v1.0",
            output_quantity=Decimal("100.0000"),
            is_active=True,
        )
        BOMLine.objects.create(
            bom=self.bom_active,
            component_item=self.raw_mat,
            quantity=Decimal("2.5000"),
        )

        # Inactive BOM for FG B consuming raw_mat
        self.bom_inactive = BillOfMaterials.objects.create(
            code="BOM-BADGE-OPT",
            finished_good=self.finished_good_b,
            version="v0.9",
            output_quantity=Decimal("50.0000"),
            is_active=False,
        )
        BOMLine.objects.create(
            bom=self.bom_inactive,
            component_item=self.raw_mat,
            quantity=Decimal("1.2000"),
        )

    def test_item_stock_and_bom_analytics_accuracy(self):
        """
        Verifies multi-warehouse stock sum, latest movement timestamp ISO formatting,
        and active-only BOM usage resolution.
        """
        qs = (
            Item.objects.filter(code__endswith="-OPT")
            .with_stock_analytics()
            .prefetch_related("used_in_boms__bom__finished_good")
        )
        item_map = {item.code: item for item in qs}

        # 1. Raw material: 50.5 + 25.25 = 75.75 kg
        rm_ser = ItemSerializer(item_map["RM-PVC-OPT"]).data
        assert rm_ser["current_stock"] == 75.75
        assert rm_ser["last_movement_at"] == self.t2.isoformat()
        # used_in must include ONLY active BOM finished goods
        assert rm_ser["used_in"] == ["Standard School ID Card"]

        # 2. Idle item: 0.0 stock, None movement, empty used_in
        idle_ser = ItemSerializer(item_map["RM-LANYARD-OPT"]).data
        assert idle_ser["current_stock"] == 0.0
        assert idle_ser["last_movement_at"] is None
        assert idle_ser["used_in"] == []

    def test_standalone_item_serializer_fallback(self):
        """
        Verifies that serializing an unannotated item instance falls back seamlessly
        and produces identical outputs.
        """
        unannotated_rm = Item.objects.get(code="RM-PVC-OPT")
        assert not hasattr(unannotated_rm, "annotated_current_stock")
        ser = ItemSerializer(unannotated_rm).data
        assert ser["current_stock"] == 75.75
        assert ser["last_movement_at"] == self.t2.isoformat()
        assert ser["used_in"] == ["Standard School ID Card"]

    def test_query_count_constant_scaling(self, django_assert_num_queries):
        """
        Verifies that Item list endpoint executes a bounded, constant number of queries
        and does NOT scale linearly with the number of items.
        """
        # Create 16 additional items to verify scaling
        for i in range(16):
            Item.objects.create(
                code=f"RM-BULK-{i:02d}-OPT",
                name=f"Bulk Item {i}",
                item_type="Raw Material",
                category=self.category,
                uom=self.uom_pcs,
            )

        url = reverse("item-list") + "?q=OPT"

        # In a naive N+1 implementation:
        # 20 items * 3 queries each = 60+ queries!
        # With with_stock_analytics() and prefetch_related:
        # 1 count query + 1 list query (with subqueries) + 1 prefetch query for used_in_boms = 3 queries!
        with django_assert_num_queries(3):
            response = self.api_client.get(url)
            assert response.status_code == status.HTTP_200_OK
            assert len(response.data.get("results", [])) >= 20
