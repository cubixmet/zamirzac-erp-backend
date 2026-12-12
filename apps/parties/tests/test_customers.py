"""
Tests for Customer model, serializers, API endpoints, and permission gates.
"""

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import Role, User
from apps.parties.models import Customer


@pytest.mark.django_db
class TestCustomerMaster:
    """Test suite for Customer model and API operations."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        # Role with full CRM permissions
        self.crm_manager_role = Role.objects.create(
            name="CRM Manager",
            matrix={
                "CRM": {"View": True, "Create": True, "Edit": True, "Delete": True}
            },
        )
        self.crm_user = User.objects.create_user(
            email="crm@zamirzac.com",
            name="CRM Officer",
            password="Password123!",
            role=self.crm_manager_role,
        )

        # Role with only View permission on CRM
        self.viewer_role = Role.objects.create(
            name="CRM Viewer",
            matrix={
                "CRM": {"View": True, "Create": False, "Edit": False, "Delete": False}
            },
        )
        self.viewer_user = User.objects.create_user(
            email="viewer@zamirzac.com",
            name="CRM Viewer",
            password="Password123!",
            role=self.viewer_role,
        )

        # Role with no CRM permission
        self.no_perm_role = Role.objects.create(
            name="No Access",
            matrix={},
        )
        self.no_perm_user = User.objects.create_user(
            email="noaccess@zamirzac.com",
            name="No Access User",
            password="Password123!",
            role=self.no_perm_role,
        )

        self.list_url = reverse("customer-list")

    def test_create_customer_model_success(self):
        """Customer model creates successfully with valid fields."""
        cust = Customer.objects.create(
            code="CUS-1001",
            name="St. Mary's Higher Secondary School",
            customer_type="School",
            city="Calicut",
            state="Kerala",
            credit_limit=50000.00,
        )
        assert cust.pk is not None
        assert str(cust) == "St. Mary's Higher Secondary School (CUS-1001)"
        assert cust.status == "Active"

    def test_customer_unique_code_constraint(self):
        """Customer code must be unique."""
        Customer.objects.create(code="CUS-1001", name="Alpha School")
        with pytest.raises(Exception):
            Customer.objects.create(code="CUS-1001", name="Beta School")

    def test_crm_user_can_list_customers(self):
        """User with CRM View permission can list customers."""
        Customer.objects.create(code="CUS-1001", name="Alpha School")
        Customer.objects.create(code="CUS-1002", name="Beta College")

        self.api_client.force_authenticate(user=self.crm_user)
        response = self.api_client.get(self.list_url)
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 2

    def test_crm_user_can_create_customer(self):
        """User with CRM Create permission can create a customer via API."""
        self.api_client.force_authenticate(user=self.crm_user)
        payload = {
            "code": "cus-1003",
            "name": "Farook College",
            "customer_type": "College",
            "city": "Feroke",
            "state": "Kerala",
            "gstin": "32ABCDE1234F1Z5",
            "credit_limit": "75000.00",
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        # Code should be auto-uppercased by serializer
        assert data["code"] == "CUS-1003"
        assert Customer.objects.filter(code="CUS-1003").exists()

    def test_viewer_cannot_create_customer(self):
        """User with only CRM View permission is blocked from creating customers (403)."""
        self.api_client.force_authenticate(user=self.viewer_user)
        payload = {
            "code": "CUS-1004",
            "name": "Unauthorized School",
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_no_permission_user_cannot_list_customers(self):
        """User without CRM permission is blocked from listing customers (403)."""
        self.api_client.force_authenticate(user=self.no_perm_user)
        response = self.api_client.get(self.list_url)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_customer_gstin_validation(self):
        """GSTIN must be 15 characters if provided."""
        self.api_client.force_authenticate(user=self.crm_user)
        payload = {
            "code": "CUS-1005",
            "name": "Invalid GSTIN School",
            "gstin": "SHORTGST",
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "gstin" in str(data)

    def test_customer_filtering(self):
        """Customers can be filtered by customer_type and search query."""
        Customer.objects.create(
            code="CUS-01", name="Calicut Academy", customer_type="School"
        )
        Customer.objects.create(
            code="CUS-02", name="Malabar Institute", customer_type="College"
        )

        self.api_client.force_authenticate(user=self.crm_user)

        # Filter by customer_type
        response = self.api_client.get(self.list_url, {"type": "School"})
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1
        assert data["results"][0]["code"] == "CUS-01"

        # Search query by name
        response = self.api_client.get(self.list_url, {"q": "Malabar"})
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1
        assert data["results"][0]["code"] == "CUS-02"
