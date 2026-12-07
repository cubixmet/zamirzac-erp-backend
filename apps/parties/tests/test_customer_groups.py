"""
Tests for CustomerGroup model, serializer, API CRUD, aggregations, and permission gates.
"""

from decimal import Decimal
import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import Role, User
from apps.parties.models import Customer, CustomerGroup
from apps.sales.models import SalesInvoice


@pytest.mark.django_db
class TestCustomerGroups:
    """Test suite for CustomerGroup master and CRM metrics."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        self.crm_role = Role.objects.create(
            name="CRM Manager",
            matrix={
                "CRM": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                    "Export": True,
                }
            },
        )
        self.crm_user = User.objects.create_user(
            email="crm-groups@zamirzac.com",
            name="CRM Officer",
            password="Password123!",
            role=self.crm_role,
        )

        self.viewer_role = Role.objects.create(
            name="CRM Viewer",
            matrix={
                "CRM": {"View": True, "Create": False, "Edit": False, "Delete": False}
            },
        )
        self.viewer_user = User.objects.create_user(
            email="viewer-groups@zamirzac.com",
            name="Viewer",
            password="Password123!",
            role=self.viewer_role,
        )

        self.no_perm_role = Role.objects.create(name="No Access", matrix={})
        self.no_perm_user = User.objects.create_user(
            email="noaccess-groups@zamirzac.com",
            name="No Access",
            password="Password123!",
            role=self.no_perm_role,
        )

        self.list_url = reverse("customer-group-list")

    def test_create_list_customer_group_and_metrics(self):
        self.api_client.force_authenticate(user=self.crm_user)

        resp = self.api_client.post(
            self.list_url,
            {
                "name": "Schools & Colleges",
                "price_list": "Institutional Rate",
                "payment_terms": "30 days",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_201_CREATED
        group_id = resp.json()["id"]

        c1 = Customer.objects.create(
            code="CUST-9001",
            name="St. Thomas School",
            customer_type="School",
            customer_group="Schools & Colleges",
        )
        c2 = Customer.objects.create(
            code="CUST-9002",
            name="MES College",
            customer_type="College",
            customer_group="schools & colleges",
        )
        SalesInvoice.objects.create(
            code="INV-G001",
            customer=c1,
            invoice_date="2026-12-01",
            status="Pending",
            total_amount=Decimal("11800.00"),
            balance_amount=Decimal("11800.00"),
        )
        SalesInvoice.objects.create(
            code="INV-G002",
            customer=c2,
            invoice_date="2026-12-02",
            status="Paid",
            total_amount=Decimal("5900.00"),
            received_amount=Decimal("5900.00"),
            balance_amount=Decimal("0.00"),
        )
        SalesInvoice.objects.create(
            code="INV-G003",
            customer=c1,
            invoice_date="2026-12-03",
            status="Cancelled",
            total_amount=Decimal("9999.00"),
            balance_amount=Decimal("9999.00"),
        )

        list_resp = self.api_client.get(self.list_url)
        assert list_resp.status_code == status.HTTP_200_OK
        rows = list_resp.json()["results"]
        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == group_id
        assert row["name"] == "Schools & Colleges"
        assert row["price_list"] == "Institutional Rate"
        assert row["payment_terms"] == "30 days"
        assert row["customer_count"] == 2
        assert row["total_sales"] == 17700.0
        assert row["outstanding"] == 11800.0
        assert len(row["customers"]) == 2

    def test_unique_case_insensitive_group_name(self):
        CustomerGroup.objects.create(name="Wholesale", price_list="Dealer", payment_terms="15 days")
        self.api_client.force_authenticate(user=self.crm_user)
        resp = self.api_client.post(
            self.list_url,
            {"name": "wholesale", "price_list": "Standard", "payment_terms": "Advance"},
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_rename_group_updates_assigned_customers_and_delete_clears(self):
        grp = CustomerGroup.objects.create(
            name="Distributors", price_list="Dealer", payment_terms="15 days"
        )
        cust = Customer.objects.create(
            code="CUST-9003", name="Malabar Agency", customer_group="Distributors"
        )

        self.api_client.force_authenticate(user=self.crm_user)
        detail_url = reverse("customer-group-detail", args=[grp.id])
        patch_resp = self.api_client.patch(
            detail_url, {"name": "Key Distributors"}, format="json"
        )
        assert patch_resp.status_code == status.HTTP_200_OK

        cust.refresh_from_db()
        assert cust.customer_group == "Key Distributors"

        del_resp = self.api_client.delete(detail_url)
        assert del_resp.status_code == status.HTTP_204_NO_CONTENT
        cust.refresh_from_db()
        assert cust.customer_group == ""

    def test_permissions_enforced(self):
        self.api_client.force_authenticate(user=self.viewer_user)
        assert self.api_client.get(self.list_url).status_code == status.HTTP_200_OK
        assert (
            self.api_client.post(
                self.list_url,
                {"name": "Blocked", "payment_terms": "Advance"},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

        self.api_client.force_authenticate(user=self.no_perm_user)
        assert self.api_client.get(self.list_url).status_code == status.HTTP_403_FORBIDDEN
