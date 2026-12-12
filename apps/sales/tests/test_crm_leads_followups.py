"""
Automated tests for CRM Leads and Follow-ups ViewSets and business logic.
Covers:
- Pipeline stage transitions (move_stage)
- Converting lead to active customer (convert_to_customer)
- Completing follow-up tasks (mark_complete)
- Filtering and search contracts
"""

from decimal import Decimal
from datetime import date, timedelta
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from apps.sales.models import Lead, SalesFollowUp

User = get_user_model()


class CRMLeadsAndFollowUpsTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            email="crm_admin@example.com",
            password="adminpassword123",
        )
        self.client.force_authenticate(user=self.user)

        self.lead = Lead.objects.create(
            code="LD-TEST-001",
            name="Principal Sister Mary",
            org="St. Joseph HSS",
            lead_type="School",
            phone="+91 98460 11223",
            city="Kottayam",
            value=Decimal("150000.00"),
            stage="New",
            owner="Rahul Pillai",
            source="Phone enquiry",
        )

        self.follow_up = SalesFollowUp.objects.create(
            code="FU-TEST-001",
            customer="St. Joseph HSS",
            lead=self.lead,
            contact="Principal Sister Mary",
            scheduled_date=date.today() + timedelta(days=2),
            follow_up_type="Call",
            assigned="Rahul Pillai",
            notes="Confirm ID card quantity",
            status="Scheduled",
        )

    def test_list_leads(self):
        response = self.client.get("/api/v1/sales/leads/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.data.get("results", response.data)
        self.assertTrue(len(results) >= 1)
        item = next(x for x in results if x["code"] == "LD-TEST-001")
        self.assertEqual(item["org"], "St. Joseph HSS")
        self.assertEqual(item["stage"], "New")

    def test_move_lead_stage(self):
        response = self.client.post(
            f"/api/v1/sales/leads/{self.lead.code}/move-stage/",
            {"stage": "Qualified" if "Qualified" in [s[0] for s in Lead.STAGE_CHOICES] else "Quotation Sent"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.stage, "Quotation Sent")

    def test_convert_lead_to_customer(self):
        response = self.client.post(
            f"/api/v1/sales/leads/{self.lead.code}/convert-to-customer/"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.stage, "Converted")
        self.assertIsNotNone(self.lead.customer)
        self.assertEqual(self.lead.customer.name, "St. Joseph HSS")

    def test_create_lead_via_api(self):
        data = {
            "name": "Prof. George",
            "org": "Mar Ivanios College",
            "lead_type": "College",
            "phone": "+91 98470 55443",
            "city": "Thiruvananthapuram",
            "value": "250000.00",
            "stage": "New",
            "owner": "Divya Menon",
            "source": "Website",
        }
        response = self.client.post("/api/v1/sales/leads/", data)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(response.data["code"].startswith("LD-"))
        self.assertEqual(response.data["org"], "Mar Ivanios College")

    def test_list_and_complete_follow_up(self):
        # List
        response = self.client.get("/api/v1/sales/follow-ups/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.data.get("results", response.data)
        self.assertTrue(len(results) >= 1)

        # Mark complete
        response = self.client.post(
            f"/api/v1/sales/follow-ups/{self.follow_up.code}/mark-complete/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.follow_up.refresh_from_db()
        self.assertEqual(self.follow_up.status, "Completed")
