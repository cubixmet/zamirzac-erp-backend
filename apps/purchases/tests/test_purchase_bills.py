"""
Tests for Purchase Bills: calculations, decoupled stage vs payment status, and overpayment checks.
"""

from decimal import Decimal
import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, StockMovement, UnitOfMeasure, WarehouseStock
from apps.core.models import Branch, Role, User
from apps.finance.models import JournalEntry
from apps.parties.models import Supplier
from apps.purchases.models import PurchaseBill


@pytest.mark.django_db
class TestPurchaseBills:
    """Test suite for Purchase Bills."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        self.purchase_manager_role = Role.objects.create(
            name="Purchase Manager",
            matrix={
                "Purchase": {"View": True, "Create": True, "Edit": True, "Delete": True}
            },
        )
        self.purchase_user = User.objects.create_user(
            email="manager@zamirzac.com",
            name="Purchase Manager",
            password="Password123!",
            role=self.purchase_manager_role,
        )

        self.viewer_role = Role.objects.create(
            name="Viewer",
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
            email="viewer@zamirzac.com",
            name="Viewer User",
            password="Password123!",
            role=self.viewer_role,
        )

        self.supplier = Supplier.objects.create(
            code="SUP-201",
            name="Apex Materials",
            state="Kerala",
            state_code="32",
        )

        cat = Category.objects.create(name="Films", slug="films")
        uom_sheet = UnitOfMeasure.objects.create(code="Sheet", name="Sheet")
        self.item_film = Item.objects.create(
            code="RM-OVL-01",
            name="Overlay Film",
            item_type="Raw Material",
            category=cat,
            uom=uom_sheet,
            purchase_price=Decimal("15.00"),
            default_tax_rate=Decimal("18.00"),
        )

        self.bill_list_url = reverse("purchase-bill-list")

    def test_create_bill_auto_codes_and_calculates_balance(self):
        """Creates bill, verifies sequential code BILL-0001 and correct balance calculation."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "supplier": self.supplier.id,
            "bill_date": "2026-10-12",
            "due_date": "2026-11-12",
            "stage": "Draft",
            "paid_amount": "500.00",
            "lines": [
                {
                    "item": self.item_film.id,
                    "quantity": "100.0000",
                    "unit_price": "20.00",
                    "discount_percentage": "0.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        # Gross = 2000, Tax = 360, Total = 2360, Paid = 500, Balance = 1860, Status = Partial
        response = self.api_client.post(self.bill_list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        assert data["code"] == "BILL-OCT-2026-0001"
        assert Decimal(data["total_amount"]) == Decimal("2360.00")
        assert Decimal(data["paid_amount"]) == Decimal("500.00")
        assert Decimal(data["balance_amount"]) == Decimal("1860.00")
        assert data["payment_status"] == "Partial"
        assert data["stage"] == "Draft"

    def test_overpayment_rejected(self):
        """Paid amount exceeding total bill amount is rejected."""
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "supplier": self.supplier.id,
            "bill_date": "2026-10-12",
            "paid_amount": "5000.00",  # exceeds total 1180
            "lines": [
                {
                    "item": self.item_film.id,
                    "quantity": "50.0000",
                    "unit_price": "20.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.bill_list_url, payload, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "paid_amount" in str(data)

    def test_stage_and_payment_status_remain_decoupled(self):
        """
        Operational stage ('Under review', 'Confirmed', 'Posted')
        is independent from payment status ('Pending', 'Partial', 'Paid').
        """
        branch = Branch.objects.create(code="BR-DEC", name="Decoupled Test Branch", is_active=True, state_code="32")
        self.api_client.force_authenticate(user=self.purchase_user)
        payload = {
            "supplier": self.supplier.id,
            "branch": branch.id,
            "bill_date": "2026-10-12",
            "stage": "Posted",
            "paid_amount": "0.00",
            "lines": [
                {
                    "item": self.item_film.id,
                    "quantity": "10.0000",
                    "unit_price": "20.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.bill_list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        # Operational stage is Posted, but payment is still Pending
        assert data["stage"] == "Posted"
        assert data["payment_status"] == "Pending"
        assert Decimal(data["balance_amount"]) == Decimal(data["total_amount"])
        # Also verify posting actually updated stock & GL
        assert WarehouseStock.objects.get(item=self.item_film, branch=branch).quantity == Decimal("10.0000")
        assert JournalEntry.objects.filter(idempotency_key=f"PURCHASE-BILL-{data['id']}").exists()

    def test_viewer_cannot_update_bill(self):
        """Viewer is blocked from editing a bill (403 Forbidden)."""
        bill = PurchaseBill.objects.create(
            code="BILL-TEST",
            supplier=self.supplier,
            bill_date="2026-10-12",
            total_amount=Decimal("100.00"),
        )
        self.api_client.force_authenticate(user=self.viewer_user)
        detail_url = reverse("purchase-bill-detail", kwargs={"pk": bill.pk})
        response = self.api_client.patch(detail_url, {"stage": "Posted"}, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_bill_alphanumeric_code_lookup_and_fields(self):
        """Tests lookup by alphanumeric bill code (e.g. BILL-ALPHA) and presence of supplier_gstin."""
        bill = PurchaseBill.objects.create(
            code="BILL-ALPHA",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Draft",
            total_amount=Decimal("150.00"),
        )
        self.api_client.force_authenticate(user=self.purchase_user)
        # Query with alphanumeric code as lookup
        detail_url = f"/api/v1/purchases/bills/{bill.code}/"
        response = self.api_client.get(detail_url)
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["code"] == "BILL-ALPHA"
        assert "supplier_gstin" in data

        # Patch via code lookup
        patch_res = self.api_client.patch(detail_url, {"stage": "Under review"}, format="json")
        assert patch_res.status_code == status.HTTP_200_OK
        assert patch_res.json()["stage"] == "Under review"

    def test_post_purchase_bill_updates_stock_and_gl(self):
        """
        Posting a purchase bill:
        1. Increases warehouse stock quantity.
        2. Creates StockMovement with direction='IN'.
        3. Creates balanced General Ledger JournalEntry.
        4. Updates bill stage to 'Posted'.
        """
        branch = Branch.objects.create(code="BR-COK", name="Cochin Branch", is_active=True, state_code="32")
        self.api_client.force_authenticate(user=self.purchase_user)

        # Initial stock should be 0
        initial_stock = WarehouseStock.objects.filter(item=self.item_film, branch=branch).first()
        assert initial_stock is None or initial_stock.quantity == Decimal("0.0000")

        create_payload = {
            "supplier": self.supplier.id,
            "branch": branch.id,
            "bill_date": "2026-10-15",
            "stage": "Confirmed",
            "lines": [
                {
                    "item": self.item_film.id,
                    "quantity": "50.0000",
                    "unit_price": "100.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        res = self.api_client.post(self.bill_list_url, create_payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        bill_data = res.json()
        bill_id = bill_data["id"]

        # Post the bill via post-bill action
        post_url = f"/api/v1/purchases/bills/{bill_id}/post-bill/"
        post_res = self.api_client.post(post_url, format="json")
        assert post_res.status_code == status.HTTP_200_OK, post_res.json()
        assert post_res.json()["success"] is True
        assert post_res.json()["stage"] == "Posted"

        # Verify Stock Movement
        movement = StockMovement.objects.filter(reference_document=bill_data["code"]).first()
        assert movement is not None
        assert movement.item == self.item_film
        assert movement.branch == branch
        assert movement.movement_type == "Purchase Receipt"
        assert movement.direction == "IN"
        assert movement.quantity == Decimal("50.0000")
        assert movement.unit_cost == Decimal("100.00")

        # Verify WarehouseStock
        stock = WarehouseStock.objects.get(item=self.item_film, branch=branch)
        assert stock.quantity == Decimal("50.0000")

        # Verify GL Journal Entry
        gl = JournalEntry.objects.filter(idempotency_key=f"PURCHASE-BILL-{bill_id}").first()
        assert gl is not None
        assert gl.status == "Posted"
        assert gl.entry_type == "Purchase"
        assert gl.total_debit == gl.total_credit
        assert gl.total_debit == Decimal("5900.00")  # 5000 + 18% tax (900)

    def test_post_purchase_bill_idempotency(self):
        """Repeatedly posting the same bill does not duplicate stock or journal entries."""
        branch = Branch.objects.create(code="BR-KZD", name="Calicut Branch", is_active=True, state_code="32")
        self.api_client.force_authenticate(user=self.purchase_user)

        create_payload = {
            "supplier": self.supplier.id,
            "branch": branch.id,
            "bill_date": "2026-10-15",
            "stage": "Confirmed",
            "lines": [
                {
                    "item": self.item_film.id,
                    "quantity": "20.0000",
                    "unit_price": "50.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        res = self.api_client.post(self.bill_list_url, create_payload, format="json")
        bill_id = res.json()["id"]

        post_url = f"/api/v1/purchases/bills/{bill_id}/post-bill/"
        # First post
        res1 = self.api_client.post(post_url, format="json")
        assert res1.status_code == status.HTTP_200_OK

        # Second post (should be idempotent)
        res2 = self.api_client.post(post_url, format="json")
        assert res2.status_code == status.HTTP_200_OK

        # Stock movements must still be exactly 1
        assert StockMovement.objects.filter(reference_document=res.json()["code"]).count() == 1

        # Warehouse stock must still be exactly 20 (not 40)
        stock = WarehouseStock.objects.get(item=self.item_film, branch=branch)
        assert stock.quantity == Decimal("20.0000")

        # Journal entry count must still be exactly 1
        assert JournalEntry.objects.filter(idempotency_key=f"PURCHASE-BILL-{bill_id}").count() == 1

    def test_posted_bill_cannot_modify_lines(self):
        """Once a purchase bill is posted, its lines cannot be modified."""
        branch = Branch.objects.create(code="BR-TCR", name="Thrissur Branch", is_active=True, state_code="32")
        self.api_client.force_authenticate(user=self.purchase_user)

        create_payload = {
            "supplier": self.supplier.id,
            "branch": branch.id,
            "bill_date": "2026-10-15",
            "stage": "Posted",
            "lines": [
                {
                    "item": self.item_film.id,
                    "quantity": "10.0000",
                    "unit_price": "50.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        res = self.api_client.post(self.bill_list_url, create_payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        bill_id = res.json()["id"]

        # Attempt to patch lines
        detail_url = f"/api/v1/purchases/bills/{bill_id}/"
        patch_res = self.api_client.patch(detail_url, {"lines": []}, format="json")
        assert patch_res.status_code == status.HTTP_400_BAD_REQUEST
        assert "Cannot modify line items" in str(patch_res.json())

    def test_extract_bill_action(self):
        """Test the AI bill extraction endpoint returns matched supplier, items, and confidence metrics."""
        import zlib
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.core.models import CompanyDocument

        self.api_client.force_authenticate(user=self.purchase_user)
        extract_url = "/api/v1/purchases/bills/extract-bill/"

        pdf_stream = zlib.compress(b"BT (Apex Materials INV-2026-881 RM-OVL-01 Overlay Film) Tj ET")
        fake_pdf = SimpleUploadedFile(
            "sample_invoice.pdf",
            b"%PDF-1.4\nstream\n" + pdf_stream + b"\nendstream",
            content_type="application/pdf",
        )
        res = self.api_client.post(extract_url, {"file": fake_pdf}, format="multipart")

        assert res.status_code == status.HTTP_200_OK
        data = res.json()
        assert data["success"] is True
        assert data["supplier"]["id"] == self.supplier.id
        assert data["invoice_number"]["value"]
        assert len(data["lines"]) > 0
        assert data["lines"][0]["item_code"] == "RM-OVL-01"
        assert data["lines"][0]["confidence"] > 0
        assert data["document_id"] is not None
        assert str(data["document_url"]).startswith("http")
        assert CompanyDocument.objects.filter(id=data["document_id"], category="Purchases").exists()

    def test_extract_bill_image_without_ocr_does_not_fabricate_items(self):
        """Image uploads without OCR return empty lines and an explicit warning instead of fake DB items."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.api_client.force_authenticate(user=self.purchase_user)
        extract_url = "/api/v1/purchases/bills/extract-bill/"
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        fake_png = SimpleUploadedFile("invoice_demo.png", png_bytes, content_type="image/png")

        res = self.api_client.post(extract_url, {"file": fake_png}, format="multipart")
        assert res.status_code == status.HTTP_200_OK
        data = res.json()
        assert data["ocr_supported"] is False
        assert data["lines"] == []
        assert data["supplier"]["id"] is None
        assert data["extraction_warning"]
        assert str(data["document_url"]).startswith("http")


