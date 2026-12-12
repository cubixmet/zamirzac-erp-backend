"""
Tests for configurable branch management, normalization, filtering, and geofence coordinates.
"""

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient
from apps.core.models import Branch, Role, User


@pytest.mark.django_db
class TestBranchManagement:
    """Test suite verifying configurable branch management."""

    @pytest.fixture(autouse=True)
    def setup_admin_user(self):
        self.api_client = APIClient()
        self.role = Role.objects.create(
            name="Admin",
            matrix={
                "Settings": {"View": True, "Create": True, "Edit": True, "Delete": True}
            },
        )
        self.user = User.objects.create_user(
            email="admin@zamirzac.com",
            name="Admin User",
            password="Password123!",
            role=self.role,
        )
        self.list_url = reverse("branch-list")

    def test_create_branch_normalizes_code(self):
        """Branch code should be converted to uppercase and trimmed."""
        self.api_client.force_authenticate(user=self.user)
        payload = {
            "code": " kl-hq ",
            "name": "Calicut HQ",
            "branch_type": "HQ",
            "city": "Kozhikode",
            "latitude": 11.2588,
            "longitude": 75.7804,
            "geofence_radius_meters": 150,
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["code"] == "KL-HQ"
        assert data["name"] == "Calicut HQ"
        assert float(data["latitude"]) == 11.2588
        assert data["geofence_radius_meters"] == 150

    def test_duplicate_branch_code_rejected(self):
        """Duplicate branch code should fail validation."""
        Branch.objects.create(code="KL-HQ", name="HQ 1")
        self.api_client.force_authenticate(user=self.user)

        payload = {"code": "KL-HQ", "name": "Duplicate HQ"}
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert data["success"] is False
        assert data["error"]["code"] == "VALIDATION_ERROR"

    def test_filter_active_branches(self):
        """Query parameter active_only=true filters out inactive branches."""
        Branch.objects.create(code="B1", name="Active Branch", is_active=True)
        Branch.objects.create(code="B2", name="Closed Branch", is_active=False)

        self.api_client.force_authenticate(user=self.user)
        response = self.api_client.get(self.list_url, {"active_only": "true"})
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1
        assert data["results"][0]["code"] == "B1"
