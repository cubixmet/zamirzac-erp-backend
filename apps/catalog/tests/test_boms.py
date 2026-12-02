"""
Tests for Bill of Materials (BOM) and BOM lines: nested serialization, constraints, and permissions.
"""

import pytest
from django.db.models import ProtectedError
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import BillOfMaterials, BOMLine, Category, Item, UnitOfMeasure
from apps.core.models import Role, User


@pytest.mark.django_db
class TestBillOfMaterials:
    """Test suite for BOM recipes and nested component lines."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        # Role with Manufacturing permissions
        self.mfg_manager_role = Role.objects.create(
            name="Manufacturing Manager",
            matrix={
                "Manufacturing": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                }
            },
        )
        self.mfg_user = User.objects.create_user(
            email="mfg@zamirzac.com",
            name="Production Incharge",
            password="Password123!",
            role=self.mfg_manager_role,
        )

        # Viewer role
        self.viewer_role = Role.objects.create(
            name="Viewer",
            matrix={
                "Manufacturing": {
                    "View": True,
                    "Create": False,
                    "Edit": False,
                    "Delete": False,
                }
            },
        )
        self.viewer_user = User.objects.create_user(
            email="mfg_viewer@zamirzac.com",
            name="Mfg Viewer",
            password="Password123!",
            role=self.viewer_role,
        )

        category = Category.objects.create(name="ID Cards", slug="id-cards")
        uom_nos = UnitOfMeasure.objects.create(code="Nos", name="Numbers")
        uom_sheet = UnitOfMeasure.objects.create(code="Sheet", name="Sheet")

        # Finished good
        self.fg_card = Item.objects.create(
            code="FG-IDC-01",
            name="Student ID Card",
            item_type="Finished Good",
            category=category,
            uom=uom_nos,
        )

        # Raw material components
        self.rm_pvc = Item.objects.create(
            code="RM-PVC-A4",
            name="A4 PVC Core",
            item_type="Raw Material",
            category=category,
            uom=uom_sheet,
        )
        self.rm_overlay = Item.objects.create(
            code="RM-OVR-A4",
            name="A4 Overlay Film",
            item_type="Raw Material",
            category=category,
            uom=uom_sheet,
        )

        self.bom_list_url = reverse("bom-list")

    def test_create_bom_model_success(self):
        """BOM recipe and BOMLines create successfully in ORM."""
        bom = BillOfMaterials.objects.create(
            code="BOM-01",
            finished_good=self.fg_card,
            version="v1",
            output_quantity=10.00,
            labour_cost=5.00,
            status="Active",
        )
        line1 = BOMLine.objects.create(
            bom=bom,
            component_item=self.rm_pvc,
            quantity=1.0000,
            wastage_percentage=2.50,
        )
        line2 = BOMLine.objects.create(
            bom=bom,
            component_item=self.rm_overlay,
            quantity=2.0000,
            wastage_percentage=1.00,
        )
        assert bom.pk is not None
        assert bom.lines.count() == 2
        assert line1.quantity == 1.0000
        assert line2.wastage_percentage == 1.00

    def test_bom_unique_finished_good_and_version(self):
        """BOM enforces unique constraint on (finished_good, version)."""
        BillOfMaterials.objects.create(
            code="BOM-01", finished_good=self.fg_card, version="v1"
        )
        with pytest.raises(Exception):
            BillOfMaterials.objects.create(
                code="BOM-02", finished_good=self.fg_card, version="v1"
            )

    def test_bom_protects_finished_good_from_deletion(self):
        """Finished good item cannot be deleted while referenced by a BOM."""
        BillOfMaterials.objects.create(
            code="BOM-01", finished_good=self.fg_card, version="v1"
        )
        with pytest.raises(ProtectedError):
            self.fg_card.delete()

    def test_mfg_user_can_create_bom_with_nested_lines(self):
        """API allows creating a BOM recipe with nested component lines in a single payload."""
        self.api_client.force_authenticate(user=self.mfg_user)
        payload = {
            "code": "BOM-IDC-V1",
            "finished_good": self.fg_card.id,
            "version": "v1",
            "output_quantity": "10.00",
            "labour_cost": "7.50",
            "status": "Active",
            "notes": "10 cards per A4 sheet layout",
            "lines": [
                {
                    "component_item": self.rm_pvc.id,
                    "quantity": "1.0000",
                    "wastage_percentage": "3.00",
                    "notes": "Core sheet",
                },
                {
                    "component_item": self.rm_overlay.id,
                    "quantity": "2.0000",
                    "wastage_percentage": "1.50",
                    "notes": "Front and back overlay",
                },
            ],
        }
        response = self.api_client.post(self.bom_list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["code"] == "BOM-IDC-V1"
        assert len(data["lines"]) == 2
        assert BillOfMaterials.objects.filter(code="BOM-IDC-V1").exists()
        created_bom = BillOfMaterials.objects.get(code="BOM-IDC-V1")
        assert created_bom.lines.count() == 2

    def test_viewer_cannot_create_bom(self):
        """User with only View permission cannot create BOM (403 Forbidden)."""
        self.api_client.force_authenticate(user=self.viewer_user)
        payload = {
            "code": "BOM-UNAUTHORIZED",
            "finished_good": self.fg_card.id,
            "version": "v1",
        }
        response = self.api_client.post(self.bom_list_url, payload, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_bom_alphanumeric_lookup_by_code(self):
        """Retrieves a BOM by its alphanumeric human code (e.g. BOM-LOOKUP)."""
        self.api_client.force_authenticate(user=self.mfg_user)
        bom = BillOfMaterials.objects.create(
            code="BOM-LOOKUP-01",
            finished_good=self.fg_card,
            version="v2",
            output_quantity=1.00,
            status="Active",
        )
        url = f"/api/v1/catalog/boms/{bom.code}/"
        response = self.api_client.get(url)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["code"] == "BOM-LOOKUP-01"

    def test_bom_auto_code_generation_when_omitted(self):
        """Creates a BOM without specifying code and verifies sequential BOM-xx is assigned."""
        self.api_client.force_authenticate(user=self.mfg_user)
        payload = {
            "finished_good": self.fg_card.id,
            "version": "v3",
            "output_quantity": "5.00",
            "status": "Active",
        }
        response = self.api_client.post(self.bom_list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["code"].startswith("BOM-")
        assert BillOfMaterials.objects.filter(code=data["code"]).exists()
