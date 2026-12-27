"""
Tests for Attendance Punch and Appeals endpoints (/api/v1/hr/attendance/punch/ and /api/v1/hr/appeals/).
Validates:
- Geofence verification against branch latitude/longitude (150m boundary).
- Resilient high-precision coordinate handling.
- Successful check-in and check-out tracking.
- Proper handling of out-of-boundary punches.
- Attendance appeals creation, approval, and rejection.
"""

from decimal import Decimal
from rest_framework import status
from rest_framework.test import APITestCase

from apps.core.models import Branch, Role, User
from apps.hr.models import AttendanceAppeal, AttendanceRecord, Department, Designation, Employee


class AttendancePunchAndAppealsTests(APITestCase):
    def setUp(self):
        self.branch = Branch.objects.create(
            code="KL-HQ",
            name="Calicut HQ",
            branch_type="HQ",
            latitude=Decimal("11.258800"),
            longitude=Decimal("75.780400"),
            geofence_radius_meters=150,
            is_active=True,
        )

        self.role = Role.objects.create(
            name="Staff Employee",
            matrix={
                "Attendance": {"View": True, "Create": True, "Edit": True, "Delete": False},
            },
        )

        self.user = User.objects.create_user(
            email="shabeer@zamirzac.com",
            password="Password123!",
            role=self.role,
            branch=self.branch,
            name="Shabeer Ali",
            is_active=True,
        )

        self.dept = Department.objects.create(name="Sales", code="SAL")
        self.desig = Designation.objects.create(title="Field Executive", code="FE", department=self.dept)

        self.employee = Employee.objects.create(
            code="EMP-01",
            name="Shabeer Ali",
            email="shabeer@zamirzac.com",
            department=self.dept,
            designation=self.desig,
            status="Active",
        )

        self.client.force_authenticate(user=self.user)

    def test_punch_checkin_inside_geofence_success(self):
        """Punches in within 50m of the Calicut HQ branch with high precision coordinate."""
        sample_selfie = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        payload = {
            "latitude": 11.2589001234567,
            "longitude": 75.7804009876543,
            "selfie": sample_selfie,
        }

        url = "/api/v1/hr/attendance/punch/"
        res = self.client.post(url, payload, format="json")

        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.assertTrue(res.data["success"])
        self.assertEqual(res.data["action"], "Check-in")
        self.assertLess(res.data["distance_meters"], 50)

        record = AttendanceRecord.objects.get(employee=self.employee)
        self.assertNotEqual(record.check_in, "")
        self.assertEqual(record.check_out, "—")
        self.assertIn("Verified GPS", record.location)

    def test_punch_checkout_updates_existing_record(self):
        """Second punch in the same day records check-out and calculates hours worked."""
        from apps.core.models import SystemSetting

        SystemSetting.objects.update_or_create(section="hr", defaults={"data": {"auto_checkout_enabled": False}})  # keep the test independent of the time of day
        sample_selfie = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        payload = {
            "latitude": 11.258800,
            "longitude": 75.780400,
            "selfie": sample_selfie,
        }
        res1 = self.client.post("/api/v1/hr/attendance/punch/", payload, format="json")
        self.assertEqual(res1.status_code, status.HTTP_200_OK)
        self.assertEqual(res1.data["action"], "Check-in")

        res2 = self.client.post("/api/v1/hr/attendance/punch/", payload, format="json")
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(res2.data["action"], "Check-out")

        record = AttendanceRecord.objects.get(employee=self.employee)
        self.assertNotEqual(record.check_out, "—")
        self.assertNotEqual(record.check_out, "")

    def test_punch_outside_geofence_fails(self):
        """Punches from 2km away triggers GEOFENCE_VIOLATION and 400 Bad Request."""
        sample_selfie = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        payload = {
            "latitude": 11.280000,
            "longitude": 75.790000,
            "selfie": sample_selfie,
        }

        res = self.client.post("/api/v1/hr/attendance/punch/", payload, format="json")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(res.data["success"])
        self.assertEqual(res.data["error"]["code"], "GEOFENCE_VIOLATION")
        self.assertGreater(res.data["error"]["distance_meters"], 150)

    def test_attendance_appeal_creation_and_approval(self):
        """Tests outside-boundary appeal submission, followed by manager approval."""
        appeal_payload = {
            "punch_type": "Check-in",
            "place": "St. Joseph's HSS, Kozhikode",
            "reason": "Client visit",
            "message": "Collecting student photos for ID card printing.",
            "distance_meters": 1200,
            "latitude": 11.248800,
            "longitude": 75.783900,
        }

        # 1. Create appeal as employee
        create_res = self.client.post("/api/v1/hr/appeals/", appeal_payload, format="json")
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        appeal_id = create_res.data["id"]
        appeal_code = create_res.data["code"]
        self.assertEqual(create_res.data["status"], "Pending")

        # 2. Self-approval must be rejected (403 Forbidden)
        self_approve_res = self.client.post(f"/api/v1/hr/appeals/{appeal_code}/approve/", {"note": "Trying to self-approve"}, format="json")
        self.assertEqual(self_approve_res.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("Self-approval is prohibited", self_approve_res.data["detail"])

        # 3. Manager/Admin approves appeal
        admin_role = Role.objects.create(
            name="Administrator",
            matrix={"Attendance": {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True}},
        )
        admin_user = User.objects.create_user(
            email="manager@zamirzac.com",
            password="Password123!",
            role=admin_role,
            branch=self.branch,
            name="Admin Manager",
            is_active=True,
        )
        self.client.force_authenticate(user=admin_user)

        approve_res = self.client.post(f"/api/v1/hr/appeals/{appeal_code}/approve/", {"note": "Approved by manager"}, format="json")
        self.assertEqual(approve_res.status_code, status.HTTP_200_OK)
        self.assertEqual(approve_res.data["status"], "Approved")

        # 4. Verify AttendanceRecord created for employee
        appeal = AttendanceAppeal.objects.get(pk=appeal_id)
        record = AttendanceRecord.objects.get(employee=self.employee, date=appeal.date)
        self.assertEqual(record.status, "Present")
        self.assertEqual(record.location, "St. Joseph's HSS, Kozhikode")

    def test_leave_type_creation_and_listing(self):
        """Tests creating a custom leave type and retrieving the list."""
        admin_role = Role.objects.create(
            name="HR Manager",
            matrix={"Attendance": {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True}},
        )
        admin_user = User.objects.create_user(
            email="hr@zamirzac.com",
            password="Password123!",
            role=admin_role,
            name="HR Exec",
            is_active=True,
        )
        self.client.force_authenticate(user=admin_user)
        payload = {
            "code": "PL",
            "name": "Paternity Leave",
            "days_per_year": 5,
            "is_paid": True,
            "carry_forward": False,
            "color": "#0ea5e9",
        }
        res = self.client.post("/api/v1/hr/leave-types/", payload, format="json")
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["code"], "PL")
        self.assertEqual(res.data["name"], "Paternity Leave")

        list_res = self.client.get("/api/v1/hr/leave-types/")
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        codes = [item["code"] for item in (list_res.data if isinstance(list_res.data, list) else list_res.data.get("results", []))]
        self.assertIn("PL", codes)

    def test_mobile_only_attendance_rejects_desktop_system_and_platform_hints(self):
        """Desktop OS platform hints must be rejected even if User-Agent string contains Mobile/Android tokens."""
        from apps.core.models import SystemSetting

        SystemSetting.objects.update_or_create(section="hr", defaults={"data": {"clockin_mobile_only": True}})
        self.client.force_authenticate(user=self.user)

        # Desktop Windows UA -> False
        r_win = self.client.get(
            "/api/v1/hr/attendance/today/",
            HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36",
        )
        self.assertEqual(r_win.status_code, status.HTTP_200_OK)
        self.assertFalse(r_win.data["is_mobile_device"])

        # Responsive DevTools UA spoof while OS Client Hint still reports Windows -> False
        r_spoof = self.client.get(
            "/api/v1/hr/attendance/today/",
            HTTP_USER_AGENT="Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 Mobile Safari/537.36",
            HTTP_SEC_CH_UA_PLATFORM='"Windows"',
            HTTP_SEC_CH_UA_MOBILE="?0",
        )
        self.assertEqual(r_spoof.status_code, status.HTTP_200_OK)
        self.assertFalse(r_spoof.data["is_mobile_device"])

        # Punch from Desktop OS with spoofed mobile UA -> 403 MOBILE_DEVICE_REQUIRED
        punch_spoof = self.client.post(
            "/api/v1/hr/attendance/punch/",
            {"action": "auto", "latitude": "11.2588", "longitude": "75.7804"},
            format="json",
            HTTP_USER_AGENT="Mozilla/5.0 (Linux; Android 13; Pixel 7) Mobile Safari/537.36",
            HTTP_SEC_CH_UA_PLATFORM='"Windows"',
        )
        self.assertEqual(punch_spoof.status_code, status.HTTP_403_FORBIDDEN)

        # Genuine mobile Android UA & Android platform hint -> True
        r_mob = self.client.get(
            "/api/v1/hr/attendance/today/",
            HTTP_USER_AGENT="Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 Mobile Safari/537.36",
            HTTP_SEC_CH_UA_PLATFORM='"Android"',
            HTTP_SEC_CH_UA_MOBILE="?1",
        )
        self.assertEqual(r_mob.status_code, status.HTTP_200_OK)
        self.assertTrue(r_mob.data["is_mobile_device"])
