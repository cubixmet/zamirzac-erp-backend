import zlib
from decimal import Decimal
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, StockMovement, UnitOfMeasure, WarehouseStock
from apps.core.models import Branch, CompanyDocument, Role, User
from apps.finance.models import JournalEntry
from apps.parties.models import Supplier
from apps.purchases.document_parser import PDFDecompressionLimitError, extract_text_from_pdf_stream
from apps.purchases.models import PurchaseBill


@pytest.mark.django_db
class TestPurchasesHardening:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.client = APIClient()
        role = Role.objects.create(
            name="Purchase Officer Sec",
            matrix={"Purchase": {"View": True, "Create": True, "Edit": True, "Delete": True}},
        )
        self.user = User.objects.create_user(
            email="purch_sec@zamirzac.com",
            name="Purchase Sec",
            password="Password123!",
            role=role,
        )
        self.client.force_authenticate(user=self.user)

        self.supplier = Supplier.objects.create(code="SUP-PSEC", name="Vendor Sec", state_code="32")
        self.supplier2 = Supplier.objects.create(code="SUP-PSEC2", name="Vendor Two", state_code="32")
        self.branch = Branch.objects.create(
            code="BR-PSEC", name="Kochi Store", branch_type="HQ", state_code="32", is_active=True
        )
        self.branch2 = Branch.objects.create(
            code="BR-PSEC2", name="Calicut Store", branch_type="DEPOT", state_code="32", is_active=True
        )
        cat = Category.objects.create(name="PVC", slug="pvc-psec")
        uom = UnitOfMeasure.objects.create(code="PCS", name="Pieces")
        self.item = Item.objects.create(
            code="ITM-PSEC",
            name="PVC Core",
            item_type="Raw Material",
            category=cat,
            uom=uom,
            purchase_price=Decimal("40.00"),
            default_tax_rate=Decimal("18.00"),
        )

    def test_create_posted_bill_creates_stock_and_gl_or_rolls_back_cleanly(self):
        # Missing active branches must return clean 400 and roll back bill creation completely
        Branch.objects.update(is_active=False)
        res_fail = self.client.post(
            "/api/v1/purchases/bills/",
            {
                "supplier": self.supplier.id,
                "bill_date": "2026-10-15",
                "stage": "Posted",
                "lines": [{"item": self.item.id, "quantity": "5.0000", "unit_price": "100.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        assert res_fail.status_code == status.HTTP_400_BAD_REQUEST
        assert "no active branch" in str(res_fail.data).lower()
        assert PurchaseBill.objects.count() == 0
        assert JournalEntry.objects.count() == 0
        assert StockMovement.objects.count() == 0

        # With active branch, create with stage="Posted" posts atomically
        Branch.objects.filter(id=self.branch.id).update(is_active=True)
        res_ok = self.client.post(
            "/api/v1/purchases/bills/",
            {
                "supplier": self.supplier.id,
                "branch": self.branch.id,
                "bill_date": "2026-10-15",
                "stage": "Posted",
                "lines": [{"item": self.item.id, "quantity": "10.0000", "unit_price": "50.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        assert res_ok.status_code == status.HTTP_201_CREATED
        data = res_ok.json()
        assert data["stage"] == "Posted"
        assert StockMovement.objects.filter(reference_document=data["code"]).count() == 1
        assert WarehouseStock.objects.get(item=self.item, branch=self.branch).quantity == Decimal("10.0000")
        assert JournalEntry.objects.filter(idempotency_key=f"PURCHASE-BILL-{data['id']}").count() == 1

    def test_draft_create_update_post_and_double_submit_idempotent(self):
        # 1. Create as Draft
        res_create = self.client.post(
            "/api/v1/purchases/bills/",
            {
                "supplier": self.supplier.id,
                "branch": self.branch.id,
                "bill_date": "2026-10-15",
                "stage": "Draft",
                "lines": [{"item": self.item.id, "quantity": "5.0000", "unit_price": "40.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        assert res_create.status_code == status.HTTP_201_CREATED
        bill_id = res_create.json()["id"]
        bill_code = res_create.json()["code"]
        assert StockMovement.objects.filter(reference_document=bill_code).count() == 0
        assert JournalEntry.objects.filter(idempotency_key=f"PURCHASE-BILL-{bill_id}").count() == 0

        # 2. Update lines and transition stage to Posted
        res_patch = self.client.patch(
            f"/api/v1/purchases/bills/{bill_id}/",
            {
                "stage": "Posted",
                "lines": [{"item": self.item.id, "quantity": "12.0000", "unit_price": "100.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        assert res_patch.status_code == status.HTTP_200_OK
        assert res_patch.json()["stage"] == "Posted"

        # 3. Double-submit post-bill twice -> still exact single GL entry and single movement
        res_post1 = self.client.post(f"/api/v1/purchases/bills/{bill_id}/post-bill/", format="json")
        res_post2 = self.client.post(f"/api/v1/purchases/bills/{bill_id}/post-bill/", format="json")
        assert res_post1.status_code == status.HTTP_200_OK
        assert res_post2.status_code == status.HTTP_200_OK

        movements = StockMovement.objects.filter(reference_document=bill_code)
        assert movements.count() == 1
        assert movements.first().quantity == Decimal("12.0000")
        assert WarehouseStock.objects.get(item=self.item, branch=self.branch).quantity == Decimal("12.0000")

        gls = JournalEntry.objects.filter(idempotency_key=f"PURCHASE-BILL-{bill_id}")
        assert gls.count() == 1
        assert gls.first().total_debit == Decimal("1416.00")

    def test_posted_bill_rejects_accounting_edits_allows_notes_and_blocks_partial_delete(self):
        res = self.client.post(
            "/api/v1/purchases/bills/",
            {
                "supplier": self.supplier.id,
                "branch": self.branch.id,
                "bill_date": "2026-10-15",
                "stage": "Posted",
                "lines": [{"item": self.item.id, "quantity": "4.0000", "unit_price": "100.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        assert res.status_code == status.HTTP_201_CREATED
        bill_id = res.json()["id"]

        for payload in (
            {"supplier": self.supplier2.id},
            {"branch": self.branch2.id},
            {"bill_date": "2026-10-20"},
            {"paid_amount": "100.00"},
            {"stage": "Draft"},
            {"lines": [{"item": self.item.id, "quantity": "99", "unit_price": "1", "tax_rate": "0"}]},
        ):
            r = self.client.patch(f"/api/v1/purchases/bills/{bill_id}/", payload, format="json")
            assert r.status_code == status.HTTP_400_BAD_REQUEST
            assert "purchase return" in str(r.data).lower() or "debit note" in str(r.data).lower()

        # Safe field notes is still allowed
        r_notes = self.client.patch(f"/api/v1/purchases/bills/{bill_id}/", {"notes": "Checked invoice"}, format="json")
        assert r_notes.status_code == status.HTTP_200_OK
        assert r_notes.json()["notes"] == "Checked invoice"

        # Partial payment bill cannot be deleted even if unposted
        draft_partial = PurchaseBill.objects.create(
            code="BILL-PART-DEL",
            supplier=self.supplier,
            branch=self.branch,
            bill_date="2026-10-15",
            stage="Draft",
            payment_status="Partial",
            total_amount=Decimal("500.00"),
            paid_amount=Decimal("100.00"),
            balance_amount=Decimal("400.00"),
        )
        r_del = self.client.delete(f"/api/v1/purchases/bills/{draft_partial.id}/")
        assert r_del.status_code == status.HTTP_400_BAD_REQUEST

    def test_line_validation_and_safe_query_params(self):
        for bad_line in (
            {"item": self.item.id, "quantity": "0", "unit_price": "10", "tax_rate": "18"},
            {"item": self.item.id, "quantity": "2", "unit_price": "-1", "tax_rate": "18"},
            {"item": self.item.id, "quantity": "2", "unit_price": "10", "discount_percentage": "105", "tax_rate": "18"},
            {"item": self.item.id, "quantity": "2", "unit_price": "10", "tax_rate": "150"},
        ):
            r_bill = self.client.post(
                "/api/v1/purchases/bills/",
                {"supplier": self.supplier.id, "bill_date": "2026-10-15", "lines": [bad_line]},
                format="json",
            )
            assert r_bill.status_code == status.HTTP_400_BAD_REQUEST
            r_po = self.client.post(
                "/api/v1/purchases/orders/",
                {"supplier": self.supplier.id, "order_date": "2026-10-15", "lines": [bad_line]},
                format="json",
            )
            assert r_po.status_code == status.HTTP_400_BAD_REQUEST

        assert self.client.get("/api/v1/purchases/orders/?supplier=abc").status_code == status.HTTP_200_OK
        assert self.client.get("/api/v1/purchases/bills/?supplier=abc").status_code == status.HTTP_200_OK
        assert self.client.get("/api/v1/purchases/returns/?bill=abc").status_code == status.HTTP_200_OK

    def test_extract_bill_rejects_disguised_files_oversized_and_zlib_bomb(self):
        extract_url = "/api/v1/purchases/bills/extract-bill/"

        # Disallowed extension
        bad_html = SimpleUploadedFile("evil.html", b"<html><script>alert(1)</script></html>", content_type="text/html")
        assert self.client.post(extract_url, {"file": bad_html}, format="multipart").status_code == status.HTTP_400_BAD_REQUEST

        # Disguised HTML renamed to .jpg
        fake_jpg = SimpleUploadedFile("fake.jpg", b"<html>not an image</html>", content_type="image/jpeg")
        assert self.client.post(extract_url, {"file": fake_jpg}, format="multipart").status_code == status.HTTP_400_BAD_REQUEST

        # Disguised text renamed to .pdf
        fake_pdf = SimpleUploadedFile("fake.pdf", b"not actually pdf", content_type="application/pdf")
        assert self.client.post(extract_url, {"file": fake_pdf}, format="multipart").status_code == status.HTTP_400_BAD_REQUEST

        # Crafted zlib decompression bomb (> 5 MB uncompressed inside valid PDF stream wrapper)
        bomb_payload = zlib.compress(b"A" * (6 * 1024 * 1024))
        bomb_pdf_bytes = b"%PDF-1.4\n1 0 obj\n<< /Length 999 >>\nstream\n" + bomb_payload + b"\nendstream\nendobj\n"

        with pytest.raises(PDFDecompressionLimitError):
            extract_text_from_pdf_stream(bomb_pdf_bytes)

        bomb_file = SimpleUploadedFile("bomb.pdf", bomb_pdf_bytes, content_type="application/pdf")
        res_bomb = self.client.post(extract_url, {"file": bomb_file}, format="multipart")
        assert res_bomb.status_code == status.HTTP_400_BAD_REQUEST
        assert "limit" in str(res_bomb.json()).lower()
        assert CompanyDocument.objects.count() == 0
