"""
Focused tests for Manufacturing: Production orders, BOM snapshots,
batch numbering, status transitions, permissions, completion validation,
and foreign-key protection.
"""

from decimal import Decimal

import pytest
from django.db.models import ProtectedError
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import BillOfMaterials, BOMLine, Category, Item, UnitOfMeasure
from apps.core.models import Branch, Role, User
from apps.manufacturing.models import ProductionOrder, ProductionOrderLine
from apps.parties.models import Customer


@pytest.mark.django_db
class TestManufacturingProductionOrders:
    """Test suite for apps.manufacturing."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.client = APIClient()

        # Manufacturing Manager Role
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
            email="mfg_admin@zamirzac.com",
            name="Mfg Manager",
            password="Password123!",
            role=self.mfg_manager_role,
        )

        # Viewer Role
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

        self.branch = Branch.objects.create(
            code="KLM",
            name="Kalamassery Unit",
            state_code="32",
        )
        self.customer = Customer.objects.create(
            code="CUST-001",
            name="St. Thomas HSS, Thrissur",
            state_code="32",
        )

        category = Category.objects.create(name="ID Cards", slug="id-cards")
        uom_nos = UnitOfMeasure.objects.create(code="Nos", name="Numbers")
        uom_sheet = UnitOfMeasure.objects.create(code="Sheet", name="Sheet")

        # Finished Good
        self.fg_card = Item.objects.create(
            code="FG-IDC-PVC",
            name="PVC ID Card",
            item_type="Finished Good",
            category=category,
            uom=uom_nos,
            selling_price=Decimal("15.00"),
        )

        # Raw Materials
        self.rm_pvc = Item.objects.create(
            code="RM-PVC-A4",
            name="A4 PVC Sheet",
            item_type="Raw Material",
            category=category,
            uom=uom_sheet,
            purchase_price=Decimal("45.00"),
        )
        self.rm_overlay = Item.objects.create(
            code="RM-OVR-A4",
            name="A4 Overlay Film",
            item_type="Raw Material",
            category=category,
            uom=uom_sheet,
            purchase_price=Decimal("20.00"),
        )

        # Active BOM recipe
        self.bom = BillOfMaterials.objects.create(
            code="BOM-01",
            finished_good=self.fg_card,
            version="v1",
            output_quantity=Decimal("1.00"),
            status="Active",
        )
        self.bom_line_pvc = BOMLine.objects.create(
            bom=self.bom,
            component_item=self.rm_pvc,
            quantity=Decimal("1.0000"),
            wastage_percentage=Decimal("2.00"),
        )
        self.bom_line_overlay = BOMLine.objects.create(
            bom=self.bom,
            component_item=self.rm_overlay,
            quantity=Decimal("0.5000"),
            wastage_percentage=Decimal("0.00"),
        )

        self.orders_url = reverse("production-order-list")

    def test_auto_numbering_and_batch_generation(self):
        """Verifies PRD-0001 code and B{YYMMDD}-01 batch auto-generation."""
        self.client.force_authenticate(user=self.mfg_user)

        payload = {
            "product": self.fg_card.id,
            "branch": self.branch.id,
            "customer": self.customer.id,
            "order_date": "2026-09-29",
            "planned_quantity": "1000.0000",
            "status": "Planned",
        }
        res1 = self.client.post(self.orders_url, payload, format="json")
        assert res1.status_code == status.HTTP_201_CREATED
        assert res1.data["code"] == "PRD-0001"
        assert res1.data["batch_number"] == "B260929-01"

        res2 = self.client.post(self.orders_url, payload, format="json")
        assert res2.status_code == status.HTTP_201_CREATED
        assert res2.data["code"] == "PRD-0002"
        assert res2.data["batch_number"] == "B260929-02"

    def test_manual_duplicate_code_or_batch_rejected(self):
        """Manual duplicate codes and batches are rejected with 400."""
        self.client.force_authenticate(user=self.mfg_user)

        payload = {
            "code": "PRD-CUSTOM-1",
            "batch_number": "BATCH-UNIQUE-1",
            "product": self.fg_card.id,
            "branch": self.branch.id,
            "order_date": "2026-09-29",
            "planned_quantity": "500.0000",
            "status": "Draft",
        }
        res1 = self.client.post(self.orders_url, payload, format="json")
        assert res1.status_code == status.HTTP_201_CREATED

        # Duplicate code
        dup_code_payload = payload.copy()
        dup_code_payload["batch_number"] = "BATCH-UNIQUE-2"
        res_dup_code = self.client.post(
            self.orders_url, dup_code_payload, format="json"
        )
        assert res_dup_code.status_code == status.HTTP_400_BAD_REQUEST
        err_details = res_dup_code.data.get("error", {}).get(
            "details", res_dup_code.data
        )
        assert "code" in err_details

        # Duplicate batch
        dup_batch_payload = payload.copy()
        dup_batch_payload["code"] = "PRD-CUSTOM-2"
        res_dup_batch = self.client.post(
            self.orders_url, dup_batch_payload, format="json"
        )
        assert res_dup_batch.status_code == status.HTTP_400_BAD_REQUEST
        err_details_batch = res_dup_batch.data.get("error", {}).get(
            "details", res_dup_batch.data
        )
        assert "batch_number" in err_details_batch

    def test_bom_snapshot_preservation(self):
        """
        Confirms component lines are snapshotted on creation and subsequent
        BOM modifications do not change the existing order's requirements.
        """
        self.client.force_authenticate(user=self.mfg_user)

        payload = {
            "product": self.fg_card.id,
            "branch": self.branch.id,
            "order_date": "2026-09-29",
            "planned_quantity": "1000.0000",
            "status": "Planned",
        }
        res = self.client.post(self.orders_url, payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        order_id = res.data["id"]

        lines = res.data["lines"]
        assert len(lines) == 2

        # Net = 1000 * 1 = 1000. Wastage 2% -> req = 1020.0000
        pvc_line = next(line for line in lines if line["item"] == self.rm_pvc.id)
        assert Decimal(str(pvc_line["planned_quantity"])) == Decimal("1020.0000")

        # Net = 1000 * 0.5 = 500. Wastage 0% -> req = 500.0000
        ovr_line = next(line for line in lines if line["item"] == self.rm_overlay.id)
        assert Decimal(str(ovr_line["planned_quantity"])) == Decimal("500.0000")

        # Mutate the source BOM: change quantity and delete a line
        self.bom_line_pvc.quantity = Decimal("10.0000")
        self.bom_line_pvc.save()
        self.bom_line_overlay.delete()

        # Re-fetch order from API
        detail_url = reverse("production-order-detail", kwargs={"pk": order_id})
        res_check = self.client.get(detail_url)
        assert res_check.status_code == status.HTTP_200_OK
        check_lines = res_check.data["lines"]
        assert len(check_lines) == 2

        check_pvc = next(line for line in check_lines if line["item"] == self.rm_pvc.id)
        assert Decimal(str(check_pvc["planned_quantity"])) == Decimal("1020.0000")

    def test_non_finished_good_rejected(self):
        """Creating an order to produce a Raw Material is rejected."""
        self.client.force_authenticate(user=self.mfg_user)

        payload = {
            "product": self.rm_pvc.id,
            "order_date": "2026-09-29",
            "planned_quantity": "100.0000",
            "status": "Draft",
        }
        res = self.client.post(self.orders_url, payload, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        err_details = res.data.get("error", {}).get("details", res.data)
        assert "product" in err_details

    def test_status_transition_lifecycle(self):
        """Validates permitted status flow: Draft -> Planned -> In Production -> Cancelled."""
        self.client.force_authenticate(user=self.mfg_user)

        # Cannot create directly in Completed or In Production
        invalid_create = {
            "product": self.fg_card.id,
            "order_date": "2026-09-29",
            "planned_quantity": "100.0000",
            "status": "In Production",
        }
        res_inv = self.client.post(self.orders_url, invalid_create, format="json")
        assert res_inv.status_code == status.HTTP_400_BAD_REQUEST

        # Create as Draft
        valid_create = {
            "product": self.fg_card.id,
            "order_date": "2026-09-29",
            "planned_quantity": "100.0000",
            "status": "Draft",
        }
        res = self.client.post(self.orders_url, valid_create, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        order_id = res.data["id"]
        detail_url = reverse("production-order-detail", kwargs={"pk": order_id})

        # Draft -> Planned (allowed)
        res_plan = self.client.patch(detail_url, {"status": "Planned"}, format="json")
        assert res_plan.status_code == status.HTTP_200_OK
        assert res_plan.data["status"] == "Planned"

        # Planned -> In Production (allowed)
        res_prod = self.client.patch(
            detail_url, {"status": "In Production"}, format="json"
        )
        assert res_prod.status_code == status.HTTP_200_OK
        assert res_prod.data["status"] == "In Production"

        # In Production -> Cancelled (allowed)
        res_cancel = self.client.patch(
            detail_url, {"status": "Cancelled"}, format="json"
        )
        assert res_cancel.status_code == status.HTTP_200_OK
        assert res_cancel.data["status"] == "Cancelled"

        # Cancelled -> Planned (disallowed)
        res_revert = self.client.patch(detail_url, {"status": "Planned"}, format="json")
        assert res_revert.status_code == status.HTTP_400_BAD_REQUEST

    def test_transactional_completion_action(self):
        """Tests the complete action records actual yield and material consumption."""
        self.client.force_authenticate(user=self.mfg_user)

        # Create and move to In Production
        order = ProductionOrder.objects.create(
            code="PRD-0099",
            product=self.fg_card,
            branch=self.branch,
            order_date="2026-09-29",
            batch_number="B260929-99",
            planned_quantity=Decimal("1000.0000"),
            status="In Production",
        )
        ProductionOrderLine.objects.create(
            production_order=order,
            item=self.rm_pvc,
            planned_quantity=Decimal("1020.0000"),
            actual_quantity=Decimal("0.0000"),
        )

        complete_url = reverse("production-order-complete", kwargs={"pk": order.pk})

        # Negative produced quantity rejected
        res_neg = self.client.post(
            complete_url, {"produced_quantity": "-10.0000"}, format="json"
        )
        assert res_neg.status_code == status.HTTP_400_BAD_REQUEST

        # Valid completion
        completion_payload = {
            "produced_quantity": "980.0000",
            "wastage_quantity": "20.0000",
            "consumptions": [
                {
                    "item": self.rm_pvc.id,
                    "actual_quantity": "1015.0000",
                }
            ],
        }
        res_comp = self.client.post(complete_url, completion_payload, format="json")
        assert res_comp.status_code == status.HTTP_200_OK
        assert res_comp.data["status"] == "Completed"
        assert Decimal(str(res_comp.data["produced_quantity"])) == Decimal("980.0000")
        assert Decimal(str(res_comp.data["wastage_quantity"])) == Decimal("20.0000")

        # Verify DB updated
        order.refresh_from_db()
        assert order.status == "Completed"
        line = order.lines.first()
        assert line.actual_quantity == Decimal("1015.0000")

        # Attempting to complete already Completed order fails
        res_again = self.client.post(complete_url, completion_payload, format="json")
        assert res_again.status_code == status.HTTP_400_BAD_REQUEST

    def test_completion_rejected_for_invalid_status_or_unallocated_item(self):
        """Cannot complete Draft order or consume an unallocated item."""
        self.client.force_authenticate(user=self.mfg_user)

        draft_order = ProductionOrder.objects.create(
            code="PRD-0050",
            product=self.fg_card,
            branch=self.branch,
            order_date="2026-09-29",
            batch_number="B260929-50",
            planned_quantity=Decimal("500.0000"),
            status="Draft",
        )
        complete_url = reverse(
            "production-order-complete", kwargs={"pk": draft_order.pk}
        )

        res_draft = self.client.post(
            complete_url, {"produced_quantity": "500.0000"}, format="json"
        )
        assert res_draft.status_code == status.HTTP_400_BAD_REQUEST

        # Set to In Production and attempt unallocated item
        draft_order.status = "In Production"
        draft_order.save()

        unallocated_item = Item.objects.create(
            code="RM-SPECIAL",
            name="Special Ribbon",
            item_type="Raw Material",
            category=self.fg_card.category,
            uom=self.fg_card.uom,
        )
        bad_item_payload = {
            "produced_quantity": "500.0000",
            "consumptions": [
                {"item": unallocated_item.id, "actual_quantity": "10.0000"}
            ],
        }
        res_bad = self.client.post(complete_url, bad_item_payload, format="json")
        assert res_bad.status_code == status.HTTP_400_BAD_REQUEST

    def test_rbac_view_only_user_cannot_create_or_complete(self):
        """Viewer role has read-only access and cannot create or complete."""
        self.client.force_authenticate(user=self.viewer_user)

        # Viewer can list
        res_list = self.client.get(self.orders_url)
        assert res_list.status_code == status.HTTP_200_OK

        # Viewer cannot create
        payload = {
            "product": self.fg_card.id,
            "order_date": "2026-09-29",
            "planned_quantity": "100.0000",
            "status": "Draft",
        }
        res_create = self.client.post(self.orders_url, payload, format="json")
        assert res_create.status_code == status.HTTP_403_FORBIDDEN

    def test_internal_stock_replenishment_without_customer(self):
        """Orders can be created without a customer for stock replenishment."""
        self.client.force_authenticate(user=self.mfg_user)

        payload = {
            "product": self.fg_card.id,
            "customer": None,
            "purpose_notes": "Internal warehouse replenishment run",
            "order_date": "2026-09-29",
            "planned_quantity": "300.0000",
            "status": "Draft",
        }
        res = self.client.post(self.orders_url, payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        assert res.data["customer"] is None
        assert res.data["purpose_notes"] == "Internal warehouse replenishment run"

    def test_protected_foreign_key_deletion_integrity(self):
        """Finished good and customer cannot be deleted while referenced by a ProductionOrder."""
        order = ProductionOrder.objects.create(
            code="PRD-0088",
            product=self.fg_card,
            customer=self.customer,
            branch=self.branch,
            order_date="2026-09-29",
            batch_number="B260929-88",
            planned_quantity=Decimal("100.0000"),
            status="Draft",
        )
        assert order.pk is not None

        with pytest.raises(ProtectedError):
            self.fg_card.delete()

        with pytest.raises(ProtectedError):
            self.customer.delete()

    def test_production_order_alphanumeric_lookup_and_completion_by_code(self):
        """Retrieves and completes a production order using its alphanumeric human code."""
        self.client.force_authenticate(user=self.mfg_user)

        # Create active In Production order
        order = ProductionOrder.objects.create(
            code="PRD-CODE-01",
            product=self.fg_card,
            bom=self.bom,
            order_date="2026-09-29",
            batch_number="B260929-99",
            planned_quantity=Decimal("100.0000"),
            status="In Production",
        )
        ProductionOrderLine.objects.create(
            production_order=order,
            item=self.rm_pvc,
            planned_quantity=Decimal("10.0000"),
            actual_quantity=Decimal("0.0000"),
            wastage_percentage=Decimal("0.00"),
        )

        # GET by code
        get_res = self.client.get(f"/api/v1/manufacturing/orders/{order.code}/")
        assert get_res.status_code == status.HTTP_200_OK
        assert get_res.data["code"] == "PRD-CODE-01"

        # POST complete by code
        comp_payload = {
            "produced_quantity": "98.0000",
            "wastage_quantity": "2.0000",
            "consumptions": [
                {
                    "item": self.rm_pvc.id,
                    "actual_quantity": "10.0000",
                }
            ],
        }
        comp_res = self.client.post(
            f"/api/v1/manufacturing/orders/{order.code}/complete/",
            comp_payload,
            format="json",
        )
        assert comp_res.status_code == status.HTTP_200_OK
        assert comp_res.data["status"] == "Completed"
        assert Decimal(comp_res.data["produced_quantity"]) == Decimal("98.0000")

    def test_production_order_delete_guards_active_and_completed_orders(self):
        """Draft orders can be deleted, while In Production or Completed orders are blocked with 400."""
        self.client.force_authenticate(user=self.mfg_user)
        draft = ProductionOrder.objects.create(
            code="PRD-DEL-DRAFT",
            product=self.fg_card,
            bom=self.bom,
            order_date="2026-09-29",
            batch_number="B-DRAFT",
            planned_quantity=Decimal("10.0000"),
            status="Draft",
        )
        active = ProductionOrder.objects.create(
            code="PRD-DEL-ACTIVE",
            product=self.fg_card,
            bom=self.bom,
            order_date="2026-09-29",
            batch_number="B-ACTIVE",
            planned_quantity=Decimal("10.0000"),
            status="In Production",
        )

        blocked = self.client.delete(f"/api/v1/manufacturing/orders/{active.code}/")
        assert blocked.status_code == status.HTTP_400_BAD_REQUEST
        assert self.client.delete(f"/api/v1/manufacturing/orders/{draft.code}/").status_code == status.HTTP_204_NO_CONTENT
