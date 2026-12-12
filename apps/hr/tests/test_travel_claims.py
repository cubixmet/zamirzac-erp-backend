"""
Automated tests for TravelClaimViewSet and Payroll TA integration.
Covers:
- Listing and filtering travel claims
- Submitting real claim with GPS coordinates and OSRM route geometry
- Approving travel claim and verifying automatic sync to PayrollSlip.ta
- Rejecting travel claim
- Deleting travel claim
"""

from decimal import Decimal
from datetime import date
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from apps.hr.models import (
    Department,
    Designation,
    Employee,
    PayrollRun,
    PayrollSlip,
    TravelClaim,
)

User = get_user_model()


class TravelClaimsIntegrationTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            email="hr_admin@example.com",
            password="adminpassword123",
        )
        self.client.force_authenticate(user=self.user)

        self.dept = Department.objects.create(code="DEP-FS", name="Field Service")
        self.desig = Designation.objects.create(code="DES-EX", title="Service Executive", department=self.dept)

        self.emp = Employee.objects.create(
            code="EMP-TRV-01",
            name="Suresh Kumar",
            email="suresh@example.com",
            phone="+91 98460 77112",
            department=self.dept,
            designation=self.desig,
            joined_date=date(2025, 1, 1),
            status="Active",
        )

        # Create active PayrollRun and PayrollSlip for the current month
        today = date.today()
        month_str = today.strftime("%b %Y")  # e.g. "Oct 2026"
        self.payroll_run = PayrollRun.objects.create(
            code=f"PR-{today.strftime('%Y-%m')}",
            month=month_str,
            status="Draft",
        )
        self.slip = PayrollSlip.objects.create(
            code=f"PS-{self.emp.code}-{today.strftime('%Y%m')}",
            payroll_run=self.payroll_run,
            employee=self.emp,
            month=month_str,
            basic=Decimal("25000.00"),
            hra=Decimal("10000.00"),
            conveyance=Decimal("2000.00"),
            special=Decimal("3000.00"),
            ta=Decimal("0.00"),
            gross=Decimal("40000.00"),
            deductions=Decimal("3000.00"),
            net=Decimal("37000.00"),
        )

        self.claim = TravelClaim.objects.create(
            code="TRV-TEST-001",
            employee=self.emp,
            claim_date=today,
            from_location="Kalamassery unit",
            to_location="Thrissur Round",
            start_latitude=Decimal("10.053800"),
            start_longitude=Decimal("76.317500"),
            end_latitude=Decimal("10.527600"),
            end_longitude=Decimal("76.214400"),
            route_geometry=[[10.0538, 76.3175], [10.5276, 76.2144]],
            km=Decimal("58.4"),
            gps_km=Decimal("58.4"),
            rate_per_km=Decimal("4.50"),
            allowance=Decimal("263.00"),
            purpose="ID card delivery",
            customer="St. Thomas HSS, Thrissur",
            status="Submitted",
            vehicle="Two-wheeler",
        )

    def test_list_travel_claims(self):
        response = self.client.get("/api/v1/hr/travel-claims/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.data.get("results", response.data)
        self.assertTrue(len(results) >= 1)
        item = next(x for x in results if x["code"] == "TRV-TEST-001")
        self.assertEqual(item["from_location"], "Kalamassery unit")
        self.assertEqual(item["to_location"], "Thrissur Round")
        self.assertEqual(float(item["start_latitude"]), 10.0538)

    def test_submit_new_claim_with_gps_route(self):
        data = {
            "employee": self.emp.pk,
            "from_location": "Calicut HQ, Palarivattom",
            "to_location": "Aluva",
            "start_latitude": "9.998400",
            "start_longitude": "76.312200",
            "end_latitude": "10.107600",
            "end_longitude": "76.351600",
            "route_geometry": [[9.9984, 76.3122], [10.1076, 76.3516]],
            "km": "14.2",
            "gps_km": "14.2",
            "rate_per_km": "4.50",
            "allowance": "64.00",
            "purpose": "Sample demo",
            "customer": "Rajagiri School",
            "vehicle": "Two-wheeler",
            "status": "Submitted",
        }
        response = self.client.post("/api/v1/hr/travel-claims/", data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(response.data["code"].startswith("TRV-"))

    def test_approve_claim_auto_syncs_payroll_ta(self):
        # Initial TA on slip is 0
        self.assertEqual(self.slip.ta, Decimal("0.00"))

        # Approve claim
        response = self.client.post(f"/api/v1/hr/travel-claims/{self.claim.code}/approve/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.claim.refresh_from_db()
        self.assertEqual(self.claim.status, "Approved")

        # Verify slip TA updated automatically
        self.slip.refresh_from_db()
        self.assertEqual(self.slip.ta, Decimal("263.00"))
        # Verify gross and net updated
        expected_gross = Decimal("40000.00") + Decimal("263.00")
        self.assertEqual(self.slip.gross, expected_gross)
        self.assertEqual(self.slip.net, expected_gross - self.slip.deductions)

    def test_reject_claim(self):
        response = self.client.post(f"/api/v1/hr/travel-claims/{self.claim.code}/reject/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.claim.refresh_from_db()
        self.assertEqual(self.claim.status, "Rejected")

    def test_delete_claim(self):
        response = self.client.delete(f"/api/v1/hr/travel-claims/{self.claim.code}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(TravelClaim.objects.filter(code=self.claim.code).exists())
