"""
Tests for Category, Unit of Measure, Item models, API, and integrity protections.
"""

from decimal import Decimal
import pytest
from django.db.models import ProtectedError
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Role, User


@pytest.mark.django_db
class TestCatalogItems:
    """Test suite for Category, UOM, and Item operations."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        # Role with full Inventory permissions
        self.inventory_manager_role = Role.objects.create(
            name="Inventory Manager",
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
            email="inv@zamirzac.com",
            name="Inventory Officer",
            password="Password123!",
            role=self.inventory_manager_role,
        )

        # Viewer role (Inventory View only)
        self.viewer_role = Role.objects.create(
            name="Inventory Viewer",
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
            email="inv_viewer@zamirzac.com",
            name="Inventory Viewer",
            password="Password123!",
            role=self.viewer_role,
        )

        # Seed standard UOM and Category
        self.uom_sheet = UnitOfMeasure.objects.create(
            code="Sheet", name="Sheet of Plastic"
        )
        self.uom_nos = UnitOfMeasure.objects.create(code="Nos", name="Numbers")
        self.category_pvc = Category.objects.create(name="PVC Cards", slug="pvc-cards")

        self.item_list_url = reverse("item-list")
        self.category_list_url = reverse("category-list")
        self.uom_list_url = reverse("uom-list")

    def test_create_item_model_success(self):
        """Item model creates successfully with associated Category and UOM."""
        item = Item.objects.create(
            code="RM-PVC-A4",
            name="A4 PVC Core Sheet (0.76mm)",
            item_type="Raw Material",
            category=self.category_pvc,
            uom=self.uom_sheet,
            purchase_price=28.50,
            selling_price=45.00,
            min_selling_price=35.00,
            default_tax_rate=18.00,
            min_stock_alert=500.00,
            max_stock_level=5000.00,
        )
        assert item.pk is not None
        assert str(item) == "A4 PVC Core Sheet (0.76mm) (RM-PVC-A4)"
        assert item.status == "Active"

    def test_item_foreign_key_protection_on_category_and_uom(self):
        """Category and UOM cannot be deleted while referenced by Items (PROTECT rule)."""
        Item.objects.create(
            code="RM-PVC-01",
            name="PVC Core",
            item_type="Raw Material",
            category=self.category_pvc,
            uom=self.uom_sheet,
        )

        with pytest.raises(ProtectedError):
            self.category_pvc.delete()

        with pytest.raises(ProtectedError):
            self.uom_sheet.delete()

    def test_inventory_user_can_create_item_via_api(self):
        """User with Inventory Create permission can create items via API."""
        self.api_client.force_authenticate(user=self.inventory_user)
        payload = {
            "code": "fg-idc-pvc",
            "name": "Standard Student ID Card (PVC)",
            "item_type": "Finished Good",
            "category": self.category_pvc.id,
            "uom": self.uom_nos.id,
            "purchase_price": "0.00",
            "selling_price": "35.00",
            "min_selling_price": "25.00",
            "default_tax_rate": "18.00",
            "min_stock_alert": "200.00",
            "max_stock_level": "10000.00",
        }
        response = self.api_client.post(self.item_list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["code"] == "FG-IDC-PVC"
        assert Item.objects.filter(code="FG-IDC-PVC").exists()

    def test_inventory_user_can_create_item_with_integer_tax_rate(self):
        """User can submit integer tax rate (e.g. 18 or 5) and it normalizes to two decimal places."""
        self.api_client.force_authenticate(user=self.inventory_user)
        payload = {
            "code": "RM-PVC-INT-TAX",
            "name": "Integer Tax Sheet",
            "item_type": "Raw Material",
            "category": self.category_pvc.id,
            "uom": self.uom_sheet.id,
            "default_tax_rate": 18,
        }
        response = self.api_client.post(self.item_list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        item = Item.objects.get(code="RM-PVC-INT-TAX")
        assert item.default_tax_rate == Decimal("18.00")

    def test_item_creation_rejects_invalid_tax_rate(self):
        """Non-GST slab rate (e.g. 15%) is rejected with 400 validation error."""
        self.api_client.force_authenticate(user=self.inventory_user)
        payload = {
            "code": "RM-INVALID-TAX",
            "name": "Invalid Tax Item",
            "item_type": "Raw Material",
            "category": self.category_pvc.id,
            "uom": self.uom_sheet.id,
            "default_tax_rate": 15,
        }
        response = self.api_client.post(self.item_list_url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_viewer_cannot_create_item(self):
        """User with only View permission is blocked from creating items (403)."""
        self.api_client.force_authenticate(user=self.viewer_user)
        payload = {
            "code": "RM-BLOCKED",
            "name": "Blocked Item",
            "item_type": "Raw Material",
            "category": self.category_pvc.id,
            "uom": self.uom_sheet.id,
        }
        response = self.api_client.post(self.item_list_url, payload, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_item_filtering(self):
        """Items can be filtered by item_type and search keyword."""
        Item.objects.create(
            code="RM-01",
            name="Raw Material Overlay",
            item_type="Raw Material",
            category=self.category_pvc,
            uom=self.uom_sheet,
        )
        Item.objects.create(
            code="FG-01",
            name="Finished Smart Card",
            item_type="Finished Good",
            category=self.category_pvc,
            uom=self.uom_nos,
        )

        self.api_client.force_authenticate(user=self.inventory_user)

        # Filter by type
        response = self.api_client.get(self.item_list_url, {"type": "Finished Good"})
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1
        assert data["results"][0]["code"] == "FG-01"

        # Search by query
        response = self.api_client.get(self.item_list_url, {"q": "Overlay"})
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1
        assert data["results"][0]["code"] == "RM-01"

    def test_category_and_uom_delete_protects_in_use_and_allows_unused(self):
        """DELETE /catalog/categories/{id}/ and /uoms/{id}/ return 400 when referenced by items and 204 when unused."""
        self.api_client.force_authenticate(user=self.inventory_user)
        Item.objects.create(
            code="RM-CAT-LOCK",
            name="Locked PVC",
            item_type="Raw Material",
            category=self.category_pvc,
            uom=self.uom_sheet,
        )
        unused_cat = Category.objects.create(name="Temporary Ribbon", slug="temp-ribbon")
        unused_uom = UnitOfMeasure.objects.create(code="Roll", name="Roll")

        blocked_cat = self.api_client.delete(f"/api/v1/catalog/categories/{self.category_pvc.id}/")
        assert blocked_cat.status_code == status.HTTP_400_BAD_REQUEST
        assert "cannot delete category" in blocked_cat.json()["error"]["message"].lower()

        blocked_uom = self.api_client.delete(f"/api/v1/catalog/uoms/{self.uom_sheet.id}/")
        assert blocked_uom.status_code == status.HTTP_400_BAD_REQUEST

        assert self.api_client.delete(f"/api/v1/catalog/categories/{unused_cat.id}/").status_code == status.HTTP_204_NO_CONTENT
        assert self.api_client.delete(f"/api/v1/catalog/uoms/{unused_uom.id}/").status_code == status.HTTP_204_NO_CONTENT
