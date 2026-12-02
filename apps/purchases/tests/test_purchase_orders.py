"""
Tests for Purchase Orders: calculations, GST splits, sequential coding, and RBAC permissions.
"""

from decimal import Decimal
import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Branch, Role, User
from apps.parties.models import Supplier


@pytest.mark.django_db
class TestPurchaseOrders:
    """Test suite for Purchase Order creation, calculations, and permissions."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        # Roles
        self.purchase_manager_role = Role.objects.create(
            name="Purchase Officer",
            matrix={
                "Purchase": {"View": True, "Create": True, "Edit": True, "Delete": True}
            },
        )
        self.purchase_user = User.objects.create_user(
            email="purchasemanager@zamirzac.com",
            name="Purchase Head",
            password="Password123!",
            role=self.purchase_manager_role,
        )

        self.viewer_role = Role.objects.create(
            name="Auditor",
            matrix={
                "Purchase": {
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

        # Branches
        self.branch_kl = Branch.objects.create(
            code="KL-HQ", name="Calicut Branch", state="Kerala", state_code="32"
        )

        # Suppliers: Kerala (Intra-state) and Tamil Nadu (Inter-state)
        self.supplier_intra = Supplier.objects.create(
            code="SUP-KL",
            name="Malabar PVC Plastics",
            state="Kerala",
            state_code="32",
            gstin="32AAKCM5519B1Z8",
        )
        self.supplier_inter = Supplier.objects.create(
            code="SUP-TN",
            name="Sivakasi Card Mills",
            state="Tamil Nadu",
            state_code="33",
            gstin="33AAHCS4412K1Z3",
        )
        self.supplier_no_state = Supplier.objects.create(
            code="SUP-NONE",
            name="Unregistered Informal Vendor",
            state="",
            state_code="",
            gstin="",
        )

        # Catalog items
        cat = Category.objects.create(name="Raw Materials", slug="raw-mat")
        uom_sheet = UnitOfMeasure.objects.create(code="Sheet", name="Sheet")
        self.item_pvc = Item.objects.create(
            code="RM-PVC-A4",
            name="A4 PVC Core",
            item_type="Raw Material",
            category=cat,
            uom=uom_sheet,
            purchase_price=Decimal("40.00"),
            default_tax_rate=Decimal("18.00"),
        )

        self.list_url = reverse("purchase-order-list")

    def test_po_server_side_calculation_math(self):
        """
        Verifies server-side Decimal computations:
        quantity: 100, unit_price: 40.00, discount: 10%
        gross: 4000.00
        discount_amount: 400.00
        taxable: 3600.00
        tax (18%): 648.00
        total: 4248.00
        """
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "supplier": self.supplier_intra.id,
            "branch": self.branch_kl.id,
            "order_date": "2026-10-12",
            "lines": [
                {
                    "item": self.item_pvc.id,
                    "quantity": "100.0000",
                    "unit_price": "40.00",
                    "discount_percentage": "10.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        assert Decimal(data["gross_amount"]) == Decimal("4000.00")
        assert Decimal(data["discount_amount"]) == Decimal("400.00")
        assert Decimal(data["taxable_amount"]) == Decimal("3600.00")
        assert Decimal(data["tax_amount"]) == Decimal("648.00")
        assert Decimal(data["total_amount"]) == Decimal("4248.00")

    def test_intra_state_gst_split_cgst_sgst(self):
        """Intra-state supply (KL -> KL) splits 18% GST into 9% CGST and 9% SGST."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "supplier": self.supplier_intra.id,
            "branch": self.branch_kl.id,
            "order_date": "2026-10-12",
            "lines": [
                {
                    "item": self.item_pvc.id,
                    "quantity": "100.0000",
                    "unit_price": "100.00",
                    "discount_percentage": "0.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        assert Decimal(data["tax_amount"]) == Decimal("1800.00")
        assert Decimal(data["cgst_amount"]) == Decimal("900.00")
        assert Decimal(data["sgst_amount"]) == Decimal("900.00")
        assert Decimal(data["igst_amount"]) == Decimal("0.00")

    def test_inter_state_gst_split_igst(self):
        """Inter-state supply (TN -> KL) charges 100% IGST with zero CGST/SGST."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "supplier": self.supplier_inter.id,
            "branch": self.branch_kl.id,
            "order_date": "2026-10-12",
            "lines": [
                {
                    "item": self.item_pvc.id,
                    "quantity": "100.0000",
                    "unit_price": "100.00",
                    "discount_percentage": "0.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        assert Decimal(data["tax_amount"]) == Decimal("1800.00")
        assert Decimal(data["cgst_amount"]) == Decimal("0.00")
        assert Decimal(data["sgst_amount"]) == Decimal("0.00")
        assert Decimal(data["igst_amount"]) == Decimal("1800.00")

    def test_missing_state_does_not_infer_tax_split(self):
        """When place-of-supply/state is missing, tax is recorded but split remains zero."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "supplier": self.supplier_no_state.id,
            "order_date": "2026-10-12",
            "lines": [
                {
                    "item": self.item_pvc.id,
                    "quantity": "10.0000",
                    "unit_price": "100.00",
                    "discount_percentage": "0.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        assert Decimal(data["tax_amount"]) == Decimal("180.00")
        assert Decimal(data["cgst_amount"]) == Decimal("0.00")
        assert Decimal(data["sgst_amount"]) == Decimal("0.00")
        assert Decimal(data["igst_amount"]) == Decimal("0.00")

    def test_sequential_code_auto_generation(self):
        """PO code auto-generates with sequential format PO-0001, PO-0002."""
        self.api_client.force_authenticate(user=self.purchase_user)
        p1 = {
            "supplier": self.supplier_intra.id,
            "order_date": "2026-10-12",
            "lines": [
                {"item": self.item_pvc.id, "quantity": "1.0000", "unit_price": "10.00"}
            ],
        }
        r1 = self.api_client.post(self.list_url, p1, format="json")
        assert r1.status_code == status.HTTP_201_CREATED
        assert r1.json()["code"] == "PO-0001"

        r2 = self.api_client.post(self.list_url, p1, format="json")
        assert r2.status_code == status.HTTP_201_CREATED
        assert r2.json()["code"] == "PO-0002"

    def test_duplicate_code_is_rejected(self):
        """Manual submission of an existing PO code is rejected (unique constraint)."""
        self.api_client.force_authenticate(user=self.purchase_user)
        p = {
            "code": "PO-CUSTOM-99",
            "supplier": self.supplier_intra.id,
            "order_date": "2026-10-12",
            "lines": [
                {"item": self.item_pvc.id, "quantity": "1.0000", "unit_price": "10.00"}
            ],
        }
        r1 = self.api_client.post(self.list_url, p, format="json")
        assert r1.status_code == status.HTTP_201_CREATED

        r2 = self.api_client.post(self.list_url, p, format="json")
        assert r2.status_code == status.HTTP_400_BAD_REQUEST

    def test_viewer_cannot_create_po(self):
        """User with only View permission is blocked from creating PO (403 Forbidden)."""
        self.api_client.force_authenticate(user=self.viewer_user)
        p = {
            "supplier": self.supplier_intra.id,
            "order_date": "2026-10-12",
            "lines": [
                {"item": self.item_pvc.id, "quantity": "1.0000", "unit_price": "10.00"}
            ],
        }
        response = self.api_client.post(self.list_url, p, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN
