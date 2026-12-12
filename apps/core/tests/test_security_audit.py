"""
Comprehensive Security and Authorization Audit Test Suite.
Verifies RBAC enforcement, authentication barriers, role escalation prevention,
system role protection, and financial/inventory safety bounds.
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
class TestSecurityAndAuthorizationAudit:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.client = APIClient()

        # System role (cannot be deleted)
        self.admin_role = Role.objects.create(
            name="Super Admin Role",
            is_system=True,
            matrix={"Settings": {"View": True, "Create": True, "Edit": True, "Delete": True}},
        )

        # Standard staff role without Settings permissions
        self.sales_role = Role.objects.create(
            name="Sales Rep",
            is_system=False,
            matrix={"Sales": {"View": True, "Create": True, "Edit": False, "Delete": False}},
        )

        # Viewer role (Read-only across all modules)
        self.viewer_role = Role.objects.create(
            name="Auditor Viewer",
            is_system=False,
            matrix={
                "Settings": {"View": True, "Create": False, "Edit": False, "Delete": False},
                "Sales": {"View": True, "Create": False, "Edit": False, "Delete": False},
                "Finance": {"View": True, "Create": False, "Edit": False, "Delete": False},
                "HR": {"View": True, "Create": False, "Edit": False, "Delete": False},
                "Employees": {"View": True, "Create": False, "Edit": False, "Delete": False},
            },
        )

        self.branch = Branch.objects.create(code="KL-HQ", name="Calicut Headquarters")

        self.admin_user = User.objects.create_user(
            email="admin@zamirzac.com",
            name="Admin User",
            password="Password123!",
            role=self.admin_role,
            branch=self.branch,
        )

        self.sales_user = User.objects.create_user(
            email="sales@zamirzac.com",
            name="Sales User",
            password="Password123!",
            role=self.sales_role,
            branch=self.branch,
        )

        self.viewer_user = User.objects.create_user(
            email="viewer@zamirzac.com",
            name="Auditor User",
            password="Password123!",
            role=self.viewer_role,
            branch=self.branch,
        )

        self.cat_pvc = Category.objects.create(name="PVC & overlay", slug="pvc-overlay")
        self.uom_nos = UnitOfMeasure.objects.create(name="Numbers", code="Nos")

    def test_unauthenticated_requests_blocked_across_modules(self):
        """Unauthenticated requests cannot access protected business APIs."""
        unauthenticated_client = APIClient()
        endpoints = [
            "/api/v1/users/",
            "/api/v1/roles/",
            "/api/v1/company/",
            "/api/v1/catalog/items/",
            "/api/v1/catalog/stock/",
            "/api/v1/catalog/movements/",
            "/api/v1/sales/orders/",
            "/api/v1/sales/invoices/",
            "/api/v1/purchases/orders/",
            "/api/v1/purchases/bills/",
            "/api/v1/finance/accounts/",
            "/api/v1/finance/journal-entries/",
            "/api/v1/hr/employees/",
            "/api/v1/hr/payroll-runs/",
            "/api/v1/hr/travel-claims/",
        ]
        for url in endpoints:
            resp = unauthenticated_client.get(url)
            assert resp.status_code == status.HTTP_401_UNAUTHORIZED, f"Expected 401 for {url}, got {resp.status_code}"

    def test_read_only_viewer_cannot_mutate_records(self):
        """Users with view-only permissions receive 403 Forbidden on create, update, delete."""
        self.client.force_authenticate(user=self.viewer_user)

        # Viewer attempts to create a new user (Create not permitted in Settings)
        res_create_user = self.client.post(
            "/api/v1/users/",
            {"name": "Hacker", "email": "hacker@domain.com", "password": "Password123!"},
            format="json",
        )
        assert res_create_user.status_code == status.HTTP_403_FORBIDDEN

        # Viewer attempts to delete a role
        res_delete_role = self.client.delete(f"/api/v1/roles/{self.sales_role.id}/")
        assert res_delete_role.status_code == status.HTTP_403_FORBIDDEN

        # Viewer attempts to create a Sales Order
        res_create_so = self.client.post(
            "/api/v1/sales/orders/",
            {"customer": "Non-existent", "items": []},
            format="json",
        )
        assert res_create_so.status_code == status.HTTP_403_FORBIDDEN

    def test_user_cannot_escalate_own_role(self):
        """A user without User management permissions cannot escalate their own role or permissions."""
        self.client.force_authenticate(user=self.sales_user)

        # Attempting to PATCH own user account via UserViewSet
        res = self.client.patch(
            f"/api/v1/users/{self.sales_user.id}/",
            {"role": self.admin_role.id},
            format="json",
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN

        # Verify role remains unchanged in database
        self.sales_user.refresh_from_db()
        assert self.sales_user.role.id == self.sales_role.id

    def test_system_role_deletion_blocked(self):
        """Even an Admin user cannot delete a system-defined role."""
        self.client.force_authenticate(user=self.admin_user)

        res = self.client.delete(f"/api/v1/roles/{self.admin_role.id}/")
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert "System-defined roles cannot be deleted" in str(res.data)
        assert Role.objects.filter(id=self.admin_role.id).exists()

    def test_sensitive_password_hashes_not_exposed(self):
        """User profile serialization does not leak password hash or internal salts."""
        self.client.force_authenticate(user=self.admin_user)

        # Test user list
        res_list = self.client.get("/api/v1/users/")
        assert res_list.status_code == status.HTTP_200_OK
        results = res_list.data.get("results", res_list.data)
        for u in results:
            assert "password" not in u
            assert "salt" not in u

        # Test auth/me
        res_me = self.client.get("/api/v1/auth/me/")
        assert res_me.status_code == status.HTTP_200_OK
        assert "password" not in res_me.data

    def test_negative_stock_deduction_prevented(self):
        """Inventory domain service strictly rejects movements exceeding available stock."""
        item = Item.objects.create(
            code="PVC-CR80",
            name="Plain White PVC Card",
            category=self.cat_pvc,
            uom=self.uom_nos,
            purchase_price=Decimal("2.50"),
            selling_price=Decimal("5.00"),
        )
        # Seed 10 units in warehouse
        record_stock_movement(
            item=item,
            branch=self.branch,
            movement_type="Purchase Receipt",
            direction="IN",
            quantity=Decimal("10.00"),
            unit_cost=Decimal("2.50"),
            reference_document="PO-100",
        )
        stock = WarehouseStock.objects.get(item=item, branch=self.branch)
        assert stock.quantity == Decimal("10.00")

        # Attempt to deduct 15 units (exceeds on-hand)
        with pytest.raises(ValidationError) as exc_info:
            record_stock_movement(
                item=item,
                branch=self.branch,
                movement_type="Sales Dispatch",
                direction="OUT",
                quantity=Decimal("15.00"),
                reference_document="SO-101",
            )
        assert "Insufficient stock" in str(exc_info.value)

        # Stock balance must remain untouched at 10.00
        stock.refresh_from_db()
        assert stock.quantity == Decimal("10.00")

    def test_duplicate_stock_movement_idempotency(self):
        """Duplicate stock movements with identical reference document are idempotently skipped."""
        item = Item.objects.create(
            code="RIB-YMCKO",
            name="Color Ribbon",
            category=self.cat_pvc,
            uom=self.uom_nos,
            purchase_price=Decimal("1200.00"),
            selling_price=Decimal("1800.00"),
        )
        # First receipt
        m1 = record_stock_movement(
            item=item,
            branch=self.branch,
            movement_type="Purchase Receipt",
            direction="IN",
            quantity=Decimal("5.00"),
            unit_cost=Decimal("1200.00"),
            reference_document="PO-200",
        )
        stock = WarehouseStock.objects.get(item=item, branch=self.branch)
        assert stock.quantity == Decimal("5.00")

        # Duplicate retry with same reference_document
        m2 = record_stock_movement(
            item=item,
            branch=self.branch,
            movement_type="Purchase Receipt",
            direction="IN",
            quantity=Decimal("5.00"),
            unit_cost=Decimal("1200.00"),
            reference_document="PO-200",
        )
        assert m1.id == m2.id
        stock.refresh_from_db()
        assert stock.quantity == Decimal("5.00")  # Did not double-count

    def test_public_health_endpoint(self):
        """Health check endpoint is publicly accessible and returns service readiness status."""
        client = APIClient()
        resp = client.get("/api/v1/health/")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["status"] == "healthy"
        assert resp.data["database"] == "connected"
