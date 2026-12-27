import base64
from decimal import Decimal
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status
from rest_framework.test import APITestCase

from apps.core.models import Branch, Role, User
from apps.hr.models import (
    AttendanceAppeal,
    AttendanceRecord,
    Department,
    Designation,
    Employee,
    PayrollRun,
    PayrollSlip,
    TravelClaim,
)


VALID_PNG_B64 = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
VALID_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
VALID_WEBP_BYTES = b"RIFF\x18\x00\x00\x00WEBP" + (b"\x00" * 16)


@pytest.mark.django_db
class TestHRSecurityHardening(APITestCase):
    def setUp(self):
        self.branch = Branch.objects.create(
            code="HQ-SEC",
            name="Calicut HQ",
            branch_type="HQ",
            latitude=Decimal("11.258800"),
            longitude=Decimal("75.780400"),
            geofence_radius_meters=150,
            is_active=True,
        )
        self.dept = Department.objects.create(name="Field Ops", code="OPS")
        self.desig = Designation.objects.create(title="Executive", code="EXE", department=self.dept)

        self.staff_role = Role.objects.create(
            name="Staff Test Role",
            matrix={
                "Attendance": {"View": True, "Create": True, "Edit": True},
                "Employees": {"View": True, "Create": True, "Edit": True, "Approve": False},
            },
        )
        self.edit_only_manager_role = Role.objects.create(
            name="Edit Only Manager",
            matrix={
                "Employees": {"View": True, "Create": True, "Edit": True, "Approve": False},
                "Attendance": {"View": True, "Create": True, "Edit": True, "Approve": False},
            },
        )
        self.hr_officer_role = Role.objects.create(
            name="HR & Payroll Officer",
            matrix={
                "Employees": {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True},
                "Attendance": {"View": True, "Create": True, "Edit": True, "Approve": True},
                "Payroll": {"View": True, "Create": True, "Edit": True},
            },
        )

        self.emp_a = Employee.objects.create(
            code="EMP-SEC-1",
            name="Alice Staff",
            email="alice@zamirzac.com",
            department=self.dept,
            designation=self.desig,
            gross_salary=Decimal("40000.00"),
            basic_salary=Decimal("20000.00"),
        )
        self.emp_b = Employee.objects.create(
            code="EMP-SEC-2",
            name="Bob Staff",
            email="bob@zamirzac.com",
            department=self.dept,
            designation=self.desig,
            gross_salary=Decimal("45000.00"),
            basic_salary=Decimal("22500.00"),
        )
        self.emp_super = Employee.objects.create(
            code="EMP-SEC-3",
            name="Super User",
            email="super@zamirzac.com",
            department=self.dept,
            designation=self.desig,
            gross_salary=Decimal("80000.00"),
            basic_salary=Decimal("40000.00"),
        )

        self.user_a = User.objects.create_user(
            email="alice@zamirzac.com",
            name="Alice Staff",
            password="Password123!",
            role=self.staff_role,
            branch=self.branch,
        )
        self.user_edit_only = User.objects.create_user(
            email="editonly@zamirzac.com",
            name="Edit Only",
            password="Password123!",
            role=self.edit_only_manager_role,
            branch=self.branch,
        )
        self.hr_officer = User.objects.create_user(
            email="hrofficer@zamirzac.com",
            name="HR Officer",
            password="Password123!",
            role=self.hr_officer_role,
            branch=self.branch,
            is_staff=False,
            is_superuser=False,
        )
        self.emp_hr_officer = Employee.objects.create(
            code="EMP-SEC-4",
            name="HR Officer",
            email="hrofficer@zamirzac.com",
            department=self.dept,
            designation=self.desig,
            gross_salary=Decimal("60000.00"),
            basic_salary=Decimal("30000.00"),
        )
        self.superuser = User.objects.create_user(
            email="super@zamirzac.com",
            name="Super User",
            password="Password123!",
            is_staff=True,
            is_superuser=True,
            branch=self.branch,
        )
        self.orphan_user = User.objects.create_user(
            email="orphan_sec@zamirzac.com",
            name="Orphan Account",
            password="Password123!",
            role=self.staff_role,
            branch=self.branch,
        )

    def test_punch_saves_valid_selfie_and_rejects_disguised_html_or_oversized(self):
        self.client.force_authenticate(user=self.user_a)

        from apps.core.models import SystemSetting

        SystemSetting.objects.update_or_create(section="hr", defaults={"data": {"auto_checkout_enabled": False}})  # keep the test independent of the time of day
        # 1. Valid PNG selfie is saved on check-in (regression fix for `if selfie_file and record.selfie`)
        res_ok = self.client.post(
            "/api/v1/hr/attendance/punch/",
            {"latitude": 11.2588, "longitude": 75.7804, "selfie": VALID_PNG_B64},
            format="json",
        )
        assert res_ok.status_code == status.HTTP_200_OK
        rec = AttendanceRecord.objects.get(employee=self.emp_a)
        assert bool(rec.selfie) is True

        # 2. Check-out with valid JPEG also saves cleanly
        jpeg_b64 = "data:image/jpeg;base64," + base64.b64encode(VALID_JPEG_BYTES).decode("ascii")
        res_out = self.client.post(
            "/api/v1/hr/attendance/punch/",
            {"latitude": 11.2588, "longitude": 75.7804, "selfie": jpeg_b64},
            format="json",
        )
        assert res_out.status_code == status.HTTP_200_OK
        rec.refresh_from_db()
        assert rec.check_out_selfie.name.endswith(".jpg")
        assert rec.selfie.name.endswith(".png")

        # 3. HTML payload disguised as image/jpeg data URI must return 400
        html_b64 = "data:image/jpeg;base64," + base64.b64encode(b"<html><script>alert(1)</script></html>").decode("ascii")
        res_html = self.client.post(
            "/api/v1/hr/attendance/punch/",
            {"latitude": 11.2588, "longitude": 75.7804, "selfie": html_b64},
            format="json",
        )
        assert res_html.status_code == status.HTTP_400_BAD_REQUEST

        # 4. Oversized (>5 MB) PNG must return 400
        big_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (5 * 1024 * 1024 + 64))
        big_b64 = "data:image/png;base64," + base64.b64encode(big_png).decode("ascii")
        res_big = self.client.post(
            "/api/v1/hr/attendance/punch/",
            {"latitude": 11.2588, "longitude": 75.7804, "selfie": big_b64},
            format="json",
        )
        assert res_big.status_code == status.HTTP_400_BAD_REQUEST

    def test_appeal_selfie_rejects_html_renamed_as_jpg_and_accepts_webp(self):
        self.client.force_authenticate(user=self.user_a)

        # Multipart HTML file renamed to evil.jpg must be rejected by content inspection
        fake_jpg = SimpleUploadedFile(
            "evil.jpg",
            b"<!DOCTYPE html><html><script>alert(1)</script></html>",
            content_type="image/jpeg",
        )
        res_fake = self.client.post(
            "/api/v1/hr/appeals/",
            {"punch_type": "Check-in", "place": "Field", "reason": "Client visit", "selfie": fake_jpg},
            format="multipart",
        )
        assert res_fake.status_code == status.HTTP_400_BAD_REQUEST
        assert AttendanceAppeal.objects.filter(employee=self.emp_a).count() == 0

        # JSON base64 disguised HTML must also be rejected
        html_b64 = "data:image/jpeg;base64," + base64.b64encode(b"<html><body>xss</body></html>").decode("ascii")
        res_fake_b64 = self.client.post(
            "/api/v1/hr/appeals/",
            {"punch_type": "Check-in", "place": "Field", "reason": "Client visit", "selfie": html_b64},
            format="json",
        )
        assert res_fake_b64.status_code == status.HTTP_400_BAD_REQUEST

        # Valid WebP image is accepted and persisted
        webp_b64 = "data:image/webp;base64," + base64.b64encode(VALID_WEBP_BYTES).decode("ascii")
        res_ok = self.client.post(
            "/api/v1/hr/appeals/",
            {"punch_type": "Check-in", "place": "Field", "reason": "Client visit", "selfie": webp_b64},
            format="json",
        )
        assert res_ok.status_code == status.HTTP_201_CREATED
        appeal = AttendanceAppeal.objects.get(pk=res_ok.data["id"])
        assert bool(appeal.selfie) is True
        assert appeal.selfie.name.endswith(".webp")

    def test_travel_claim_isolation_hr_officer_access_approve_permission_and_self_approval_block(self):
        claim_a = TravelClaim.objects.create(
            code="TRV-SEC-A",
            employee=self.emp_a,
            from_location="Calicut",
            to_location="Kochi",
            allowance=Decimal("500.00"),
            status="Submitted",
        )
        claim_b = TravelClaim.objects.create(
            code="TRV-SEC-B",
            employee=self.emp_b,
            from_location="Kochi",
            to_location="Trivandrum",
            allowance=Decimal("700.00"),
            status="Submitted",
        )
        claim_super = TravelClaim.objects.create(
            code="TRV-SEC-SUP",
            employee=self.emp_super,
            from_location="Kannur",
            to_location="Calicut",
            allowance=Decimal("300.00"),
            status="Submitted",
        )
        claim_hr = TravelClaim.objects.create(
            code="TRV-SEC-HR",
            employee=self.emp_hr_officer,
            from_location="Malappuram",
            to_location="Calicut",
            allowance=Decimal("250.00"),
            status="Submitted",
        )

        # 1. Non-HR employee sees only own claims
        self.client.force_authenticate(user=self.user_a)
        res_list = self.client.get("/api/v1/hr/travel-claims/")
        assert res_list.status_code == status.HTTP_200_OK
        codes = [item["code"] for item in res_list.data["results"]]
        assert codes == ["TRV-SEC-A"]
        assert self.client.get(f"/api/v1/hr/travel-claims/{claim_b.code}/").status_code == status.HTTP_404_NOT_FOUND

        # 2. Non-staff HR & Payroll Officer sees ALL claims
        self.client.force_authenticate(user=self.hr_officer)
        res_hr_list = self.client.get("/api/v1/hr/travel-claims/")
        assert res_hr_list.status_code == status.HTTP_200_OK
        hr_codes = {item["code"] for item in res_hr_list.data["results"]}
        assert {"TRV-SEC-A", "TRV-SEC-B", "TRV-SEC-SUP", "TRV-SEC-HR"}.issubset(hr_codes)

        # 3. Manager with Edit=True but Approve=False gets 403 on approve and reject
        self.client.force_authenticate(user=self.user_edit_only)
        assert self.client.post(f"/api/v1/hr/travel-claims/{claim_a.code}/approve/").status_code == status.HTTP_403_FORBIDDEN
        assert self.client.post(f"/api/v1/hr/travel-claims/{claim_a.code}/reject/").status_code == status.HTTP_403_FORBIDDEN

        # 4. Self-approval and self-rejection blocked for everyone (HR officer AND superuser)
        self.client.force_authenticate(user=self.hr_officer)
        assert self.client.post(f"/api/v1/hr/travel-claims/{claim_hr.code}/approve/").status_code == status.HTTP_403_FORBIDDEN
        assert self.client.post(f"/api/v1/hr/travel-claims/{claim_hr.code}/reject/").status_code == status.HTTP_403_FORBIDDEN

        self.client.force_authenticate(user=self.superuser)
        res_super_self = self.client.post(f"/api/v1/hr/travel-claims/{claim_super.code}/approve/")
        assert res_super_self.status_code == status.HTTP_403_FORBIDDEN
        res_super_self_reject = self.client.post(f"/api/v1/hr/travel-claims/{claim_super.code}/reject/")
        assert res_super_self_reject.status_code == status.HTTP_403_FORBIDDEN

        # 5. Approving ANOTHER employee's claim succeeds when user holds Approve
        self.client.force_authenticate(user=self.hr_officer)
        res_other = self.client.post(f"/api/v1/hr/travel-claims/{claim_a.code}/approve/")
        assert res_other.status_code == status.HTTP_200_OK
        assert res_other.data["status"] == "Approved"

    def test_orphan_user_without_employee_gets_400_on_appeal_and_travel_claim(self):
        self.client.force_authenticate(user=self.orphan_user)

        res_appeal = self.client.post(
            "/api/v1/hr/appeals/",
            {"punch_type": "Check-in", "place": "Field", "reason": "Client visit"},
            format="json",
        )
        assert res_appeal.status_code == status.HTTP_400_BAD_REQUEST
        assert "No active employee profile" in str(res_appeal.data)
        assert AttendanceAppeal.objects.count() == 0

        res_claim = self.client.post(
            "/api/v1/hr/travel-claims/",
            {
                "from_location": "Calicut",
                "to_location": "Kochi",
                "allowance": "200.00",
                "purpose": "Client visit",
            },
            format="json",
        )
        assert res_claim.status_code == status.HTTP_400_BAD_REQUEST
        assert "No active employee profile" in str(res_claim.data)
        assert TravelClaim.objects.count() == 0

    def test_payroll_generate_monthly_idempotent_across_month_name_variants(self):
        self.client.force_authenticate(user=self.hr_officer)

        res1 = self.client.post("/api/v1/hr/payroll-runs/generate_monthly/", {"month": "Oct 2026"}, format="json")
        res_repeat = self.client.post("/api/v1/hr/payroll-runs/generate_monthly/", {"month": "Oct 2026"}, format="json")
        res2 = self.client.post("/api/v1/hr/payroll-runs/generate_monthly/", {"month": "October 2026"}, format="json")

        assert res1.status_code == status.HTTP_200_OK
        assert res_repeat.status_code == status.HTTP_200_OK
        assert res2.status_code == status.HTTP_200_OK

        runs = PayrollRun.objects.filter(code="PR-2026-10")
        assert runs.count() == 1
        assert res1.data["id"] == res_repeat.data["id"] == res2.data["id"]
        active_emp_count = Employee.objects.filter(is_active=True).count()
        assert PayrollSlip.objects.filter(payroll_run=runs.first()).count() == active_emp_count
        assert PayrollSlip.objects.filter(employee=self.emp_a, payroll_run=runs.first()).count() == 1

    def test_payroll_generate_monthly_acquires_advisory_lock_on_postgresql(self):
        from unittest.mock import MagicMock, patch
        from apps.hr.views import _acquire_payroll_month_lock

        self.client.force_authenticate(user=self.hr_officer)
        with patch("apps.hr.views._acquire_payroll_month_lock") as mock_lock:
            res_short = self.client.post("/api/v1/hr/payroll-runs/generate_monthly/", {"month": "Nov 2026"}, format="json")
            res_long = self.client.post("/api/v1/hr/payroll-runs/generate_monthly/", {"month": "November 2026"}, format="json")

        assert res_short.status_code == status.HTTP_200_OK
        assert res_long.status_code == status.HTTP_200_OK
        assert mock_lock.call_args_list[0].args == ("PR-2026-11",)
        assert mock_lock.call_args_list[1].args == ("PR-2026-11",)

        fake_cursor = MagicMock()
        fake_cm = MagicMock()
        fake_cm.__enter__.return_value = fake_cursor
        fake_cm.__exit__.return_value = False
        with (
            patch("apps.hr.views.connection.vendor", "postgresql"),
            patch("apps.hr.views.connection.cursor", return_value=fake_cm),
        ):
            _acquire_payroll_month_lock("PR-2026-11")

        fake_cursor.execute.assert_called_once()
        sql_arg, params_arg = fake_cursor.execute.call_args[0]
        assert "pg_advisory_xact_lock" in sql_arg
        lock_key = params_arg[0]
        assert isinstance(lock_key, int)
        assert -(2**63) <= lock_key < 2**63
