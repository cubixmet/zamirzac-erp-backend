"""Follow-up regression tests for Notifications, AuditLog RBAC, UserMeView, and CompanyDocument uploads."""

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import AuditLog, CompanyDocument, Notification, Role, User


@pytest.mark.django_db
class TestCoreFollowUps:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.client = APIClient()
        self.settings_role = Role.objects.create(
            name="Settings Admin",
            matrix={"Settings": {"View": True}, "Documents": {"View": True, "Create": True}},
        )
        self.reports_only_role = Role.objects.create(
            name="Reports Viewer",
            matrix={"Reports": {"View": True, "Export": True}},
        )
        self.user_a = User.objects.create_user(
            email="usera@zamirzac.com",
            name="User A",
            password="StrongPassword99!",
            role=self.settings_role,
        )
        self.user_b = User.objects.create_user(
            email="userb@zamirzac.com",
            name="User B",
            password="StrongPassword99!",
            role=self.reports_only_role,
        )

    def test_notification_dismiss_allows_own_only_blocks_other_and_global(self):
        own_notif = Notification.objects.create(user=self.user_a, title="Own Alert", body="Hello A")
        other_notif = Notification.objects.create(user=self.user_b, title="Other Alert", body="Hello B")
        global_notif = Notification.objects.create(user=None, title="Global Alert", body="Broadcast")

        self.client.force_authenticate(user=self.user_a)

        # Can delete own personal notification (Dismiss button)
        res_own = self.client.delete(f"/api/v1/notifications/{own_notif.id}/")
        assert res_own.status_code == status.HTTP_204_NO_CONTENT
        assert not Notification.objects.filter(id=own_notif.id).exists()

        # Cannot delete another user's notification
        res_other = self.client.delete(f"/api/v1/notifications/{other_notif.id}/")
        assert res_other.status_code in (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)
        assert Notification.objects.filter(id=other_notif.id).exists()

        # Cannot delete global broadcast
        res_global = self.client.delete(f"/api/v1/notifications/{global_notif.id}/")
        assert res_global.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        assert Notification.objects.filter(id=global_notif.id).exists()

        # Cannot POST spoofed notifications
        assert (
            self.client.post("/api/v1/notifications/", {"title": "Spoof"}, format="json").status_code
            == status.HTTP_405_METHOD_NOT_ALLOWED
        )

    def test_notification_clear_all_leaves_global_broadcast_untouched(self):
        own_notif = Notification.objects.create(user=self.user_a, title="Mine", is_read=False)
        global_notif = Notification.objects.create(user=None, title="Global", is_read=False)

        self.client.force_authenticate(user=self.user_a)
        res = self.client.post("/api/v1/notifications/clear-all/")
        assert res.status_code == status.HTTP_200_OK
        assert res.data["deleted_count"] == 1
        assert not Notification.objects.filter(id=own_notif.id).exists()

        # Global broadcast must remain intact and unread for other users
        global_notif.refresh_from_db()
        assert global_notif.is_read is False

    def test_notification_mark_read_and_mark_all_read_leave_global_broadcasts_untouched(self):
        own_notif = Notification.objects.create(user=self.user_a, title="Mine", is_read=False)
        other_notif = Notification.objects.create(user=self.user_b, title="Other", is_read=False)
        global_notif = Notification.objects.create(user=None, title="Broadcast", is_read=False)

        self.client.force_authenticate(user=self.user_a)

        # Marking global broadcast directly is blocked (shared is_read flag)
        res_global = self.client.post(f"/api/v1/notifications/{global_notif.id}/mark-read/", {"read": True}, format="json")
        assert res_global.status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        global_notif.refresh_from_db()
        assert global_notif.is_read is False

        # mark-all-read marks user_a's notifications read, leaves global & user_b untouched
        res_all = self.client.post("/api/v1/notifications/mark-all-read/")
        assert res_all.status_code == status.HTTP_200_OK
        assert res_all.data["updated_count"] == 1
        own_notif.refresh_from_db()
        other_notif.refresh_from_db()
        global_notif.refresh_from_db()
        assert own_notif.is_read is True
        assert other_notif.is_read is False
        assert global_notif.is_read is False

        # Marking own notification unread/read works
        res_own = self.client.post(f"/api/v1/notifications/{own_notif.id}/mark-read/", {"read": False}, format="json")
        assert res_own.status_code == status.HTTP_200_OK
        own_notif.refresh_from_db()
        assert own_notif.is_read is False

    def test_notification_serializer_exposes_is_broadcast_flag(self):
        own_notif = Notification.objects.create(user=self.user_a, title="Personal", body="Only A")
        global_notif = Notification.objects.create(user=None, title="System", body="Everyone")

        self.client.force_authenticate(user=self.user_a)
        res = self.client.get("/api/v1/notifications/")
        assert res.status_code == status.HTTP_200_OK
        items = res.data["results"] if isinstance(res.data, dict) else res.data
        by_id = {item["id"]: item for item in items}
        assert by_id[own_notif.id]["is_broadcast"] is False
        assert by_id[global_notif.id]["is_broadcast"] is True

    def test_audit_log_requires_settings_only_not_reports(self):
        AuditLog.objects.create(user=self.user_a, user_name="User A", action="Login", module="Auth")

        self.client.force_authenticate(user=self.user_b)
        assert self.client.get("/api/v1/activity/").status_code == status.HTTP_403_FORBIDDEN

        self.client.force_authenticate(user=self.user_a)
        assert self.client.get("/api/v1/activity/").status_code == status.HTTP_200_OK

    def test_auth_me_patch_accepts_profile_fields_and_blocks_privilege_fields(self):
        self.client.force_authenticate(user=self.user_b)
        res = self.client.patch(
            "/api/v1/auth/me/",
            {
                "name": "User B Updated",
                "phone": "+91 9876543210",
                "department": "Sales",
                "role": self.settings_role.id,
                "is_staff": True,
                "is_superuser": True,
                "email": "hijacked@zamirzac.com",
            },
            format="json",
        )
        assert res.status_code == status.HTTP_200_OK
        self.user_b.refresh_from_db()
        assert self.user_b.name == "User B Updated"
        assert self.user_b.phone == "+91 9876543210"
        assert self.user_b.department == "Sales"
        assert self.user_b.role_id == self.reports_only_role.id
        assert self.user_b.is_staff is False
        assert self.user_b.is_superuser is False
        assert self.user_b.email == "userb@zamirzac.com"

    @pytest.mark.parametrize("bad_name", ["evil.html", "xss.svg", "payload.js", "malware.exe", "run.sh"])
    def test_company_document_rejects_dangerous_extensions(self, bad_name):
        self.client.force_authenticate(user=self.user_a)
        upload = SimpleUploadedFile(bad_name, b"<script>alert(1)</script>", content_type="text/html")
        res = self.client.post(
            "/api/v1/documents/",
            {"name": bad_name, "category": "Other", "file": upload},
            format="multipart",
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert CompanyDocument.objects.filter(name=bad_name).count() == 0

    @pytest.mark.parametrize("good_name", ["spec.pdf", "photo.png", "sheet.xlsx", "notes.txt", "data.csv", "doc.docx"])
    def test_company_document_allows_safe_extensions(self, good_name):
        self.client.force_authenticate(user=self.user_a)
        upload = SimpleUploadedFile(good_name, b"safe content", content_type="application/octet-stream")
        res = self.client.post(
            "/api/v1/documents/",
            {"name": good_name, "category": "Other", "file": upload},
            format="multipart",
        )
        assert res.status_code == status.HTTP_201_CREATED
        assert CompanyDocument.objects.filter(id=res.data["id"]).exists()

    def test_company_document_download_sets_attachment_and_nosniff(self):
        self.client.force_authenticate(user=self.user_a)
        upload = SimpleUploadedFile("contract.pdf", b"%PDF-1.4 sample", content_type="application/pdf")
        res = self.client.post(
            "/api/v1/documents/",
            {"name": "contract.pdf", "category": "Other", "file": upload},
            format="multipart",
        )
        assert res.status_code == status.HTTP_201_CREATED
        doc_id = res.data["id"]

        dl = self.client.get(f"/api/v1/documents/{doc_id}/download/")
        assert dl.status_code == status.HTTP_200_OK
        assert dl.headers.get("X-Content-Type-Options") == "nosniff"
        assert "attachment" in (dl.headers.get("Content-Disposition") or "").lower()

        # Role without Documents View permission receives 403 Forbidden
        self.client.force_authenticate(user=self.user_b)
        dl_denied = self.client.get(f"/api/v1/documents/{doc_id}/download/")
        assert dl_denied.status_code == status.HTTP_403_FORBIDDEN

        # Filename header injection / traversal characters are sanitized
        import io
        from unittest.mock import patch

        doc = CompanyDocument.objects.get(id=doc_id)
        doc.file.name = '..\\..\\evil";\r\nname.pdf'
        self.client.force_authenticate(user=self.user_a)
        with (
            patch("apps.core.views.CompanyDocumentViewSet.get_object", return_value=doc),
            patch.object(doc.file, "open", return_value=io.BytesIO(b"%PDF-1.4")),
        ):
            dl_sanitized = self.client.get(f"/api/v1/documents/{doc_id}/download/")
        assert dl_sanitized.status_code == status.HTTP_200_OK
        disp = dl_sanitized.headers.get("Content-Disposition") or ""
        assert disp == 'attachment; filename="evil_name.pdf"'

    def test_custom_exception_handler_converts_django_validation_error_to_400(self):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.test import APIRequestFactory
        from rest_framework.views import APIView
        from apps.common.exceptions import custom_exception_handler

        req = APIRequestFactory().get("/dummy/")
        view = APIView()

        resp_list = custom_exception_handler(DjangoValidationError("Invalid business state"), {"view": view, "request": req})
        assert resp_list is not None
        assert resp_list.status_code == status.HTTP_400_BAD_REQUEST
        assert resp_list.data["success"] is False
        assert resp_list.data["error"]["code"] == "VALIDATION_ERROR"
        assert "Invalid business state" in resp_list.data["error"]["message"]

        resp_dict = custom_exception_handler(DjangoValidationError({"branch": "Select a branch"}), {"view": view, "request": req})
        assert resp_dict is not None
        assert resp_dict.status_code == status.HTTP_400_BAD_REQUEST
        assert resp_dict.data["error"]["code"] == "VALIDATION_ERROR"
        assert "branch" in resp_dict.data["error"]["details"]

    def test_custom_exception_handler_logs_runtime_error_and_hides_internals(self, caplog):
        import logging
        from rest_framework.test import APIRequestFactory
        from rest_framework.views import APIView
        from apps.common.exceptions import custom_exception_handler

        req = APIRequestFactory().get("/dummy/")
        view = APIView()

        with caplog.at_level(logging.ERROR, logger="apps.common.exceptions"):
            resp = custom_exception_handler(
                RuntimeError("secret database password leaked in exception"),
                {"view": view, "request": req},
            )

        assert resp is not None
        assert resp.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert resp.data["success"] is False
        assert resp.data["error"]["code"] == "SERVER_ERROR"
        assert resp.data["error"]["details"] is None
        assert "secret database password" not in str(resp.data)
        assert "Traceback" not in str(resp.data)
        assert any("Unhandled server exception" in rec.message for rec in caplog.records)

    def test_financial_reconciliation_includes_partial_purchase_bills(self):
        from datetime import date
        from decimal import Decimal
        from apps.finance.services import get_system_financial_reconciliation
        from apps.parties.models import Supplier
        from apps.purchases.models import PurchaseBill

        sup = Supplier.objects.create(code="SUP-REC", name="Reconcile Supplier")
        PurchaseBill.objects.create(
            code="BILL-REC-PARTIAL",
            supplier=sup,
            bill_date=date(2026, 10, 15),
            stage="Posted",
            payment_status="Partial",
            total_amount=Decimal("1000.00"),
            paid_amount=Decimal("400.00"),
            balance_amount=Decimal("600.00"),
        )
        PurchaseBill.objects.create(
            code="BILL-REC-PENDING",
            supplier=sup,
            bill_date=date(2026, 10, 16),
            stage="Posted",
            payment_status="Pending",
            total_amount=Decimal("250.00"),
            paid_amount=Decimal("0.00"),
            balance_amount=Decimal("250.00"),
        )

        rec = get_system_financial_reconciliation()
        assert Decimal(rec["accounts_payable"]["unpaid_bills_balance"]) == Decimal("850.00")
