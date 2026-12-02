"""
Tests for Supplier and Transporter models, serializers, API endpoints, and permission gates.
"""

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import Role, User
from apps.parties.models import Supplier, Transporter


@pytest.mark.django_db
class TestSupplierAndTransporter:
    """Test suite for Supplier and Transporter models and API operations."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        # Role with full Purchase permissions
        self.purchase_manager_role = Role.objects.create(
            name="Purchase Manager",
            matrix={
                "Purchase": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                },
                "Settings": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                },
            },
        )
        self.purchase_user = User.objects.create_user(
            email="purchase@zamirzac.com",
            name="Purchase Officer",
            password="Password123!",
            role=self.purchase_manager_role,
        )

        # Viewer role (Purchase View only)
        self.viewer_role = Role.objects.create(
            name="Viewer",
            matrix={
                "Purchase": {
                    "View": True,
                    "Create": False,
                    "Edit": False,
                    "Delete": False,
                },
                "Settings": {
                    "View": True,
                    "Create": False,
                    "Edit": False,
                    "Delete": False,
                },
            },
        )
        self.viewer_user = User.objects.create_user(
            email="viewer@zamirzac.com",
            name="Viewer User",
            password="Password123!",
            role=self.viewer_role,
        )

        self.supplier_list_url = reverse("supplier-list")
        self.transporter_list_url = reverse("transporter-list")

    def test_create_supplier_model_success(self):
        """Supplier model creates successfully with valid attributes."""
        sup = Supplier.objects.create(
            code="SUP-201",
            name="Apex Card Technologies Ltd",
            category="PVC & overlay",
            contact_person="Ramesh Patel",
            payment_terms="30 days",
            rating=5,
        )
        assert sup.pk is not None
        assert str(sup) == "Apex Card Technologies Ltd (SUP-201)"
        assert sup.status == "Active"

    def test_supplier_unique_code_constraint(self):
        """Supplier code must be unique."""
        Supplier.objects.create(code="SUP-201", name="Supplier One")
        with pytest.raises(Exception):
            Supplier.objects.create(code="SUP-201", name="Supplier Two")

    def test_supplier_rating_validation(self):
        """Supplier rating must be between 1 and 5."""
        sup = Supplier(code="SUP-999", name="Bad Rating Supplier", rating=6)
        with pytest.raises(ValidationError):
            sup.full_clean()

    def test_purchase_user_can_list_suppliers(self):
        """User with Purchase View permission can list suppliers."""
        Supplier.objects.create(code="SUP-201", name="Supplier One")
        Supplier.objects.create(code="SUP-202", name="Supplier Two")

        self.api_client.force_authenticate(user=self.purchase_user)
        response = self.api_client.get(self.supplier_list_url)
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 2

    def test_purchase_user_can_create_supplier(self):
        """User with Purchase Create permission can create a supplier."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "code": "sup-203",
            "name": "Zebra Ribbon Corp",
            "category": "Thermal ribbons",
            "payment_terms": "Advance",
            "rating": 4,
            "gstin": "32AABCU9603R1ZM",
        }
        response = self.api_client.post(self.supplier_list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["code"] == "SUP-203"
        assert Supplier.objects.filter(code="SUP-203").exists()

    def test_viewer_cannot_create_supplier(self):
        """Viewer cannot create a supplier (403 Forbidden)."""
        self.api_client.force_authenticate(user=self.viewer_user)
        payload = {"code": "SUP-204", "name": "Unauthorized Supplier"}
        response = self.api_client.post(self.supplier_list_url, payload, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_transporter_crud(self):
        """Transporter entity can be created and retrieved."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "code": "TRN-01",
            "name": "SpeedPost Malabar Express",
            "vehicle_types": "Van, Parcel Truck",
            "contact_person": "Manoj Kumar",
        }
        response = self.api_client.post(
            self.transporter_list_url, payload, format="json"
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert Transporter.objects.filter(code="TRN-01").exists()

    def test_supplier_auto_code_generation(self):
        """Supplier creation without code automatically assigns code like SUP-XXX."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {"name": "Auto Coded Vendor", "city": "Kochi"}
        response = self.api_client.post(self.supplier_list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["code"].startswith("SUP-")
        assert Supplier.objects.filter(code=data["code"]).exists()

    def test_supplier_lookup_by_code(self):
        """Supplier detail endpoint allows lookup by alphanumeric code (e.g. SUP-201)."""
        sup = Supplier.objects.create(code="SUP-LOOKUP", name="Lookup Vendor")
        self.api_client.force_authenticate(user=self.purchase_user)
        detail_url = f"/api/v1/parties/suppliers/{sup.code}/"
        response = self.api_client.get(detail_url)
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == sup.name
