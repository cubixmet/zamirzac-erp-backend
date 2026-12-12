import pytest
from rest_framework.test import APIClient
from apps.core.models import Role, User
from apps.hr.models import (
    Department, Designation, Employee, AttendanceRecord,
    LeaveRequest, PayrollRun, PayrollSlip, TravelClaim
)

@pytest.fixture
def hr_setup():
    admin_role = Role.objects.create(name="HR Manager", matrix={
        "Employees": {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True},
        "Attendance": {"View": True, "Create": True, "Edit": True, "Delete": True},
        "Payroll": {"View": True, "Create": True, "Edit": True, "Delete": True},
    })
    viewer_role = Role.objects.create(name="HR Viewer", matrix={
        "Employees": {"View": True, "Create": False, "Edit": False, "Delete": False},
        "Attendance": {"View": True, "Create": False, "Edit": False, "Delete": False},
        "Payroll": {"View": True, "Create": False, "Edit": False, "Delete": False},
    })

    admin_user = User.objects.create_user(
        email="hradmin@zamirzac.com",
        password="Password123!",
        role=admin_role,
        is_active=True
    )
    viewer_user = User.objects.create_user(
        email="hrviewer@zamirzac.com",
        password="Password123!",
        role=viewer_role,
        is_active=True
    )

    dept = Department.objects.create(name="Engineering", code="ENG")
    desig = Designation.objects.create(title="Software Engineer", code="SWE")
    emp = Employee.objects.create(
        code="EMP-101",
        name="Test User",
        email="testuser@zamirzac.com",
        phone="9876543210",
        department=dept,
        designation=desig,
        status="Active",
        gross_salary=50000.00,
        basic_salary=30000.00
    )

    return {
        "admin_user": admin_user,
        "viewer_user": viewer_user,
        "dept": dept,
        "desig": desig,
        "emp": emp,
    }

def get_items(resp_data):
    if isinstance(resp_data, dict) and "results" in resp_data:
        return resp_data["results"]
    return resp_data

@pytest.mark.django_db
class TestHRModelsAndAPIs:
    def test_department_and_employee_listing(self, hr_setup):
        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        # Test Department API
        resp = client.get("/api/v1/hr/departments/")
        assert resp.status_code == 200
        items = get_items(resp.data)
        assert len(items) >= 1
        assert items[0]["code"] == "ENG"

        # Test Employee API
        resp = client.get("/api/v1/hr/employees/")
        assert resp.status_code == 200
        items = get_items(resp.data)
        assert len(items) >= 1
        assert items[0]["code"] == "EMP-101"

    def test_attendance_and_leaves(self, hr_setup):
        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        # Create attendance record
        AttendanceRecord.objects.create(
            employee=hr_setup["emp"],
            date="2026-10-13",
            status="Present",
            check_in="09:00 AM",
            check_out="06:00 PM"
        )
        resp = client.get("/api/v1/hr/attendance/")
        assert resp.status_code == 200
        items = get_items(resp.data)
        assert any(r.get("employee_code") == "EMP-101" for r in items)

        # Create leave request
        LeaveRequest.objects.create(
            code="LV-2026-999",
            employee=hr_setup["emp"],
            leave_type="CL",
            from_date="2026-10-14",
            to_date="2026-10-15",
            days=2.0,
            reason="Family function",
            status="Requested"
        )
        resp = client.get("/api/v1/hr/leaves/")
        assert resp.status_code == 200
        items = get_items(resp.data)
        assert any(item["code"] == "LV-2026-999" for item in items)

    def test_payroll_and_travel(self, hr_setup):
        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        # Create payroll run
        pr = PayrollRun.objects.create(
            code="PR-2026-10",
            month="October 2026",
            gross_amount=50000.00,
            deductions_amount=4000.00,
            net_amount=46000.00,
            status="Draft"
        )
        PayrollSlip.objects.create(
            code="PS-2026-10-101",
            payroll_run=pr,
            employee=hr_setup["emp"],
            month="October 2026",
            gross=50000.00,
            deductions=4000.00,
            net=46000.00
        )
        resp = client.get("/api/v1/hr/payroll-runs/")
        assert resp.status_code == 200
        items = get_items(resp.data)
        assert any(p["month"] == "October 2026" for p in items)

        # Create travel claim
        TravelClaim.objects.create(
            code="TC-2026-999",
            employee=hr_setup["emp"],
            from_location="Cochin",
            to_location="Bangalore",
            purpose="Client Workshop",
            allowance=4500.00,
            status="Approved"
        )
        resp = client.get("/api/v1/hr/travel-claims/")
        assert resp.status_code == 200
        items = get_items(resp.data)
        assert any(t["code"] == "TC-2026-999" for t in items)

    def test_viewer_permission_restriction(self, hr_setup):
        client = APIClient()
        client.force_authenticate(user=hr_setup["viewer_user"])

        # Viewer can read
        resp = client.get("/api/v1/hr/departments/")
        assert resp.status_code == 200

        # Viewer cannot create department
        resp = client.post("/api/v1/hr/departments/", {"name": "HR", "code": "HR"})
        assert resp.status_code in [403, 405]

    def test_employee_code_lookup_and_auto_generation(self, hr_setup):
        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        # Test lookup by alphanumeric code
        resp = client.get(f"/api/v1/hr/employees/{hr_setup['emp'].code}/")
        assert resp.status_code == 200
        assert resp.data["code"] == hr_setup["emp"].code

        # Test auto-generation of employee code
        payload = {
            "name": "Keerthana S",
            "email": "keerthana@zamirzac.com",
            "department": hr_setup["dept"].id,
            "status": "Active",
            "basic_salary": "25000.00",
            "gross_salary": "35000.00",
        }
        res_create = client.post("/api/v1/hr/employees/", payload, format="json")
        assert res_create.status_code == 201
        assert res_create.data["code"].startswith("EMP-")

    def test_leave_approval_and_rejection_actions(self, hr_setup):
        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        leave = LeaveRequest.objects.create(
            code="LV-2026-001",
            employee=hr_setup["emp"],
            leave_type="CL",
            from_date="2026-10-20",
            to_date="2026-10-21",
            days=2.0,
            status="Requested",
        )

        # Test lookup by code
        res_get = client.get(f"/api/v1/hr/leaves/{leave.code}/")
        assert res_get.status_code == 200
        assert res_get.data["code"] == "LV-2026-001"

        # Approve action
        res_approve = client.post(f"/api/v1/hr/leaves/{leave.code}/approve/")
        assert res_approve.status_code == 200
        assert res_approve.data["status"] == "Approved"

        # Reject action
        res_reject = client.post(f"/api/v1/hr/leaves/{leave.code}/reject/")
        assert res_reject.status_code == 200
        assert res_reject.data["status"] == "Rejected"

    def test_travel_claim_approval_action(self, hr_setup):
        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        claim = TravelClaim.objects.create(
            code="TRV-099",
            employee=hr_setup["emp"],
            from_location="Calicut",
            to_location="Kozhikode Depot",
            allowance=250.00,
            status="Submitted",
        )

        res_approve = client.post(f"/api/v1/hr/travel-claims/{claim.code}/approve/")
        assert res_approve.status_code == 200
        assert res_approve.data["status"] == "Approved"

    def test_payroll_run_advance_status_action(self, hr_setup):
        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        pr = PayrollRun.objects.create(
            code="PR-2026-11",
            month="November 2026",
            status="Draft",
        )

        # Advance Draft -> Review
        res1 = client.post(f"/api/v1/hr/payroll-runs/{pr.code}/advance_status/")
        assert res1.status_code == 200
        assert res1.data["status"] == "Review"

        # Advance Review -> Approved
        res2 = client.post(f"/api/v1/hr/payroll-runs/{pr.code}/advance_status/")
        assert res2.status_code == 200
        assert res2.data["status"] == "Approved"

        # Advance Approved -> Processed
        res3 = client.post(f"/api/v1/hr/payroll-runs/{pr.code}/advance_status/")
        assert res3.status_code == 200
        assert res3.data["status"] == "Processed"
        assert res3.data["processed_date"] is not None

    def test_create_leave_and_travel_with_employee_code(self, hr_setup):
        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        # Create leave request using employee code
        leave_payload = {
            "employee": hr_setup["emp"].code,
            "leave_type": "SL",
            "from_date": "2026-10-25",
            "to_date": "2026-10-26",
            "days": "2.0",
            "reason": "Health checkup",
        }
        res_leave = client.post("/api/v1/hr/leaves/", leave_payload, format="json")
        assert res_leave.status_code == 201
        assert res_leave.data["employee_code"] == hr_setup["emp"].code
        assert res_leave.data["code"].startswith("LV-")

        # Create travel claim using employee code
        travel_payload = {
            "employee": hr_setup["emp"].code,
            "from_location": "Thrissur",
            "to_location": "Ernakulam",
            "km": "75.0",
            "rate_per_km": "4.50",
            "allowance": "337.50",
            "purpose": "Site Inspection",
        }
        res_travel = client.post("/api/v1/hr/travel-claims/", travel_payload, format="json")
        assert res_travel.status_code == 201
        assert res_travel.data["employee_code"] == hr_setup["emp"].code
        assert res_travel.data["code"].startswith("TRV-")

    def test_employee_creation_email_atomic_flow(self, hr_setup, monkeypatch):
        """
        Tests strict employee creation behavior:
        1. No email -> rejected with 400.
        2. Email delivery fails -> rejected with 400 and rolled back from DB.
        3. Email delivery succeeds -> 201 created and User account provisioned.
        """
        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        # 1. Missing email
        payload_no_email = {
            "name": "No Email Emp",
            "department": hr_setup["dept"].id,
            "designation": hr_setup["desig"].id,
            "phone": "9998887771",
            "email": "",
            "gross_salary": 40000,
            "basic_salary": 20000,
        }
        resp = client.post("/api/v1/hr/employees/", payload_no_email, format="json")
        assert resp.status_code == 400
        assert "Valid email address is required" in resp.data["detail"]

        # 2. Email failure simulation -> Rollback
        def mock_failed_send(*args, **kwargs):
            return {"success": False, "error": "SMTP server connection timed out"}

        monkeypatch.setattr("apps.hr.views.send_employee_welcome_email", mock_failed_send)

        payload_fail = {
            "name": "Failed Delivery Emp",
            "department": hr_setup["dept"].id,
            "designation": hr_setup["desig"].id,
            "phone": "9998887772",
            "email": "fail_delivery@zamirzac.com",
            "gross_salary": 45000,
            "basic_salary": 22500,
        }
        resp_fail = client.post("/api/v1/hr/employees/", payload_fail, format="json")
        assert resp_fail.status_code == 400
        assert "Email delivery failed" in resp_fail.data["detail"]
        assert not Employee.objects.filter(email="fail_delivery@zamirzac.com").exists()
        assert not User.objects.filter(email="fail_delivery@zamirzac.com").exists()

        # 3. Email success simulation -> Created & User account provisioned
        def mock_success_send(*args, **kwargs):
            return {"success": True, "recipient": "success_delivery@zamirzac.com", "password": "mock#Password1"}

        monkeypatch.setattr("apps.hr.views.send_employee_welcome_email", mock_success_send)

        payload_success = {
            "name": "Success Delivery Emp",
            "department": hr_setup["dept"].id,
            "designation": hr_setup["desig"].id,
            "phone": "9998887773",
            "email": "success_delivery@zamirzac.com",
            "gross_salary": 50000,
            "basic_salary": 25000,
        }
        resp_success = client.post("/api/v1/hr/employees/", payload_success, format="json")
        assert resp_success.status_code == 201
        assert Employee.objects.filter(email="success_delivery@zamirzac.com").exists()
        assert User.objects.filter(email="success_delivery@zamirzac.com").exists()

    def test_payroll_slip_object_level_permissions(self, hr_setup):
        """
        Tests object-level authorization on payroll slips:
        1. Regular employees can ONLY list and view their own payslips.
        2. Regular employees CANNOT access another employee's payslip by ID (returns 404).
        3. HR Managers can view all employee payslips.
        """
        staff_role = Role.objects.create(name="Staff", matrix={"Payroll": {"View": True, "Create": False, "Edit": False, "Delete": False}})

        # Create two separate employees with user accounts
        user_a = User.objects.create_user(email="emp_a@zamirzac.com", name="Employee A", password="Password123!", role=staff_role)
        emp_a = Employee.objects.create(code="EMP-A", name="Employee A", email="emp_a@zamirzac.com", department=hr_setup["dept"], designation=hr_setup["desig"], gross_salary=40000, basic_salary=20000)

        User.objects.create_user(email="emp_b@zamirzac.com", name="Employee B", password="Password123!", role=staff_role)
        emp_b = Employee.objects.create(code="EMP-B", name="Employee B", email="emp_b@zamirzac.com", department=hr_setup["dept"], designation=hr_setup["desig"], gross_salary=55000, basic_salary=27500)

        payroll_run = PayrollRun.objects.create(code="PR-OCT-2026", month="Oct 2026", status="Processed")
        slip_a = PayrollSlip.objects.create(code="SLIP-A-OCT-2026", payroll_run=payroll_run, employee=emp_a, month="Oct 2026", gross=40000, net=35000)
        slip_b = PayrollSlip.objects.create(code="SLIP-B-OCT-2026", payroll_run=payroll_run, employee=emp_b, month="Oct 2026", gross=55000, net=48000)

        # Test User A (Employee A) accessing slips
        client_a = APIClient()
        client_a.force_authenticate(user=user_a)

        # User A listing slips: should only see Slip A
        resp = client_a.get("/api/v1/hr/payroll-slips/")
        assert resp.status_code == 200
        items = get_items(resp.data)
        item_ids = [item["id"] for item in items]
        assert slip_a.id in item_ids
        assert slip_b.id not in item_ids

        # User A accessing their own slip by ID: 200 OK
        resp_a = client_a.get(f"/api/v1/hr/payroll-slips/{slip_a.id}/")
        assert resp_a.status_code == 200
        assert resp_a.data["id"] == slip_a.id

        # User A attempting to access User B's slip by ID: 404 Not Found (Object-level security denial)
        resp_b_forbidden = client_a.get(f"/api/v1/hr/payroll-slips/{slip_b.id}/")
        assert resp_b_forbidden.status_code == 404

        # Test HR Manager accessing slips: sees all slips
        client_admin = APIClient()
        client_admin.force_authenticate(user=hr_setup["admin_user"])
        resp_admin = client_admin.get("/api/v1/hr/payroll-slips/")
        assert resp_admin.status_code == 200
        admin_items = get_items(resp_admin.data)
        admin_ids = [item["id"] for item in admin_items]
        assert slip_a.id in admin_ids
        assert slip_b.id in admin_ids

    def test_payroll_generate_monthly_with_attendance_and_lop(self, hr_setup):
        """
        Verify that POST /api/v1/hr/payroll-runs/generate_monthly/ calculates
        pro-rated salary deductions based on actual attendance (Absent / Half Day)
        and approved Loss of Pay (LOP / Unpaid) leaves.
        """
        emp = hr_setup["emp"]  # gross: 50000, basic: 30000
        # Add 1 Absent day and 1 Half Day in Oct 2026
        AttendanceRecord.objects.create(
            employee=emp,
            date="2026-10-05",
            status="Absent",
            check_in="00:00",
            check_out="00:00",
        )
        AttendanceRecord.objects.create(
            employee=emp,
            date="2026-10-06",
            status="Half Day",
            check_in="09:00",
            check_out="13:00",
        )
        # Add 1 approved Unpaid leave day
        LeaveRequest.objects.create(
            employee=emp,
            leave_type="Unpaid",
            from_date="2026-10-12",
            to_date="2026-10-12",
            days=1,
            reason="Personal emergency without balance",
            status="Approved",
        )

        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        resp = client.post("/api/v1/hr/payroll-runs/generate_monthly/", {"month": "Oct 2026"}, format="json")
        assert resp.status_code == 200
        data = resp.data
        assert "slips" in data
        assert len(data["slips"]) >= 1

        emp_slip = next((s for s in data["slips"] if s["employee"] == emp.id or s.get("employee_code") == emp.code), None)
        assert emp_slip is not None

        # Standard 30 payroll days:
        # LOP days = 1 (absent) + 0.5 (half day) + 1 (unpaid leave) = 2.5 days
        # Working days = 30 - 2.5 = 27.5 days
        assert emp_slip["lop_days"] in (2, 3)
        assert emp_slip["working_days"] in (27, 28)

        expected_lop_ded = round((50000.0 * 2.5) / 30.0, 2)
        expected_gross = round(50000.0 - expected_lop_ded, 2)
        assert float(emp_slip["gross"]) == expected_gross
        assert float(emp_slip["net"]) > 0

    def test_employee_bank_account_masking_lifecycle(self, hr_setup, monkeypatch):
        """
        Employee API keeps account_number write-only, exposes account_number_masked,
        leaves stored number intact when omitted on PATCH/PUT, rejects masked values with 400,
        and allows updating with a new full account number.
        """
        monkeypatch.setattr(
            "apps.hr.views.send_employee_welcome_email",
            lambda *args, **kwargs: {"success": True},
        )
        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        create_payload = {
            "name": "Masked Bank Emp",
            "department": hr_setup["dept"].id,
            "designation": hr_setup["desig"].id,
            "phone": "9998887774",
            "email": "maskedbank@zamirzac.com",
            "bank_name": "HDFC Bank",
            "account_number": "112233445566",
            "gross_salary": 40000,
            "basic_salary": 20000,
        }
        create_res = client.post("/api/v1/hr/employees/", create_payload, format="json")
        assert create_res.status_code == 201
        emp_id = create_res.data["id"]
        assert "account_number" not in create_res.data
        assert create_res.data["account_number_masked"] == "•••• •••• 5566"

        detail_res = client.get(f"/api/v1/hr/employees/{emp_id}/")
        assert detail_res.status_code == 200
        assert "account_number" not in detail_res.data
        assert detail_res.data["account_number_masked"] == "•••• •••• 5566"

        list_res = client.get("/api/v1/hr/employees/")
        assert list_res.status_code == 200
        emp_row = next(r for r in get_items(list_res.data) if r["id"] == emp_id)
        assert "account_number" not in emp_row
        assert emp_row["account_number_masked"] == "•••• •••• 5566"

        # PATCH without account_number leaves DB untouched
        patch_res = client.patch(
            f"/api/v1/hr/employees/{emp_id}/",
            {"bank_name": "ICICI Bank", "basic_salary": "22000.00"},
            format="json",
        )
        assert patch_res.status_code == 200
        assert Employee.objects.get(pk=emp_id).account_number == "112233445566"
        assert patch_res.data["account_number_masked"] == "•••• •••• 5566"

        # PUT without account_number leaves DB untouched
        put_res = client.put(
            f"/api/v1/hr/employees/{emp_id}/",
            {
                "name": "Masked Bank Emp Updated",
                "department": hr_setup["dept"].id,
                "designation": hr_setup["desig"].id,
                "phone": "9998887774",
                "email": "maskedbank@zamirzac.com",
                "bank_name": "SBI",
                "gross_salary": 42000,
                "basic_salary": 22000,
            },
            format="json",
        )
        assert put_res.status_code == 200
        assert Employee.objects.get(pk=emp_id).account_number == "112233445566"

        # PATCH with masked string returns 400 and never overwrites
        for bad_val in ["•••• •••• 5566", "···· 5566", "XXXX5566", "****5566"]:
            bad_res = client.patch(
                f"/api/v1/hr/employees/{emp_id}/",
                {"account_number": bad_val},
                format="json",
            )
            assert bad_res.status_code == 400
            details = bad_res.data.get("error", {}).get("details", bad_res.data)
            assert "account_number" in details
            assert Employee.objects.get(pk=emp_id).account_number == "112233445566"

        # PATCH with new full account number updates DB
        new_res = client.patch(
            f"/api/v1/hr/employees/{emp_id}/",
            {"account_number": "998877661234"},
            format="json",
        )
        assert new_res.status_code == 200
        assert "account_number" not in new_res.data
        assert new_res.data["account_number_masked"] == "•••• •••• 1234"
        assert Employee.objects.get(pk=emp_id).account_number == "998877661234"

    def test_welcome_email_deduplicates_burst_sends(self, hr_setup, monkeypatch):
        """
        Rapid duplicate resend-welcome calls within the cooldown window must send
        only a single email and must not overwrite the user's password.
        """
        from django.core.cache import cache

        cache.clear()
        sent_calls = []

        def fake_send_welcome(employee, raw_password, frontend_url=None, request_user=None):
            sent_calls.append((employee.email, raw_password))
            return {"success": True, "recipient": employee.email}

        monkeypatch.setattr("apps.hr.views.send_employee_welcome_email", fake_send_welcome)
        monkeypatch.setattr(
            "apps.hr.services.email_notifications.send_employee_welcome_email",
            fake_send_welcome,
        )

        emp = Employee.objects.create(
            code="EMP-DEDUPE",
            name="Dedupe Emp",
            email="dedupe_emp@zamirzac.com",
            department=hr_setup["dept"],
            designation=hr_setup["desig"],
            gross_salary=40000,
            basic_salary=20000,
        )

        client = APIClient()
        client.force_authenticate(user=hr_setup["admin_user"])

        first = client.post(f"/api/v1/hr/employees/{emp.id}/resend-welcome/")
        assert first.status_code == 200
        assert len(sent_calls) == 1

        user = User.objects.get(email="dedupe_emp@zamirzac.com")
        first_hash = user.password

        second = client.post(f"/api/v1/hr/employees/{emp.id}/resend-welcome/")
        assert second.status_code == 429

        sys_admin = User.objects.create_superuser(
            email="sysadmin_dedupe@zamirzac.com",
            name="Sys Admin",
            password="Password123!",
        )
        client.force_authenticate(user=sys_admin)
        third = client.post(f"/api/v1/users/{user.id}/resend-welcome/")
        assert third.status_code == 429
        assert len(sent_calls) == 1

        user.refresh_from_db()
        assert user.password == first_hash

        # AuditLog fallback also blocks a resend within cooldown even if cache is empty
        from apps.core.models import AuditLog

        cache.clear()
        emp2 = Employee.objects.create(
            code="EMP-DEDUPE2",
            name="Dedupe Emp 2",
            email="dedupe_audit@zamirzac.com",
            department=hr_setup["dept"],
            designation=hr_setup["desig"],
            gross_salary=40000,
            basic_salary=20000,
        )
        AuditLog.objects.create(
            action="Welcome Email Sent",
            module="HR",
            record=emp2.code,
            description="Welcome email with credentials dispatched to dedupe_audit@zamirzac.com",
        )
        client.force_authenticate(user=hr_setup["admin_user"])
        fourth = client.post(f"/api/v1/hr/employees/{emp2.id}/resend-welcome/")
        assert fourth.status_code == 429
        assert len(sent_calls) == 1



