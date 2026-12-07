"""
Tests for the unified CRM Activities feed endpoint (/api/v1/sales/activities/).
"""

from datetime import date
from decimal import Decimal
import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.communication.models import WhatsAppMessage
from apps.core.models import Role, User
from apps.parties.models import Customer
from apps.sales.models import CustomerPayment, Quotation, SalesFollowUp, SalesInvoice


@pytest.mark.django_db
class TestCrmActivitiesFeed:
    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.client = APIClient()
        self.crm_role = Role.objects.create(
            name="CRM Export Role",
            matrix={
                "CRM": {"View": True, "Export": True},
            },
        )
        self.crm_user = User.objects.create_user(
            email="crm-act@zamirzac.com",
            name="CRM User",
            password="Password123!",
            role=self.crm_role,
        )
        self.no_access_role = Role.objects.create(name="Blocked", matrix={})
        self.no_access_user = User.objects.create_user(
            email="blocked-act@zamirzac.com",
            name="Blocked User",
            password="Password123!",
            role=self.no_access_role,
        )

        self.customer = Customer.objects.create(
            code="CUST-ACT-1",
            name="St. Jude School",
            customer_type="School",
        )
        self.other_customer = Customer.objects.create(
            code="CUST-ACT-2",
            name="Alpha Traders",
            customer_type="Business",
        )

        SalesFollowUp.objects.create(
            code="FU-ACT-1",
            customer=self.customer.name,
            contact="Principal",
            scheduled_date=date(2026, 12, 4),
            follow_up_type="Call",
            assigned="Salman",
            notes="Discussed ID card renewal",
            status="Scheduled",
        )
        Quotation.objects.create(
            code="QT-ACT-1",
            customer=self.customer,
            quotation_date=date(2026, 12, 4),
            status="Sent",
            total_amount=Decimal("11800.00"),
            assigned_owner=self.crm_user,
        )
        inv = SalesInvoice.objects.create(
            code="INV-ACT-1",
            customer=self.customer,
            invoice_date=date(2026, 12, 4),
            status="Pending",
            total_amount=Decimal("11800.00"),
            balance_amount=Decimal("11800.00"),
            salesperson=self.crm_user,
        )
        CustomerPayment.objects.create(
            code="RCPT-ACT-1",
            customer=self.customer,
            invoice=inv,
            payment_date=date(2026, 12, 4),
            amount=Decimal("5000.00"),
            payment_mode="UPI",
            status="Cleared",
        )
        WhatsAppMessage.objects.create(
            code="MSG-ACT-1",
            channel="WhatsApp",
            recipient_name=self.customer.name,
            customer=self.customer,
            message_type="Invoice delivery",
            document_reference="INV-ACT-1",
            body="Invoice attached",
            status="Sent",
        )
        SalesInvoice.objects.create(
            code="INV-ACT-2",
            customer=self.other_customer,
            invoice_date=date(2026, 12, 4),
            status="Pending",
            total_amount=Decimal("2000.00"),
            balance_amount=Decimal("2000.00"),
        )

        self.list_url = reverse("sales-activity-list")
        self.export_url = reverse("sales-activity-export")

    def test_combined_feed_and_filters(self):
        self.client.force_authenticate(user=self.crm_user)
        resp = self.client.get(self.list_url)
        assert resp.status_code == status.HTTP_200_OK
        results = resp.json()["results"]
        kinds = {r["kind"] for r in results}
        assert {"Call", "Quotation", "Sale", "Payment", "Message"}.issubset(kinds)

        # Filter by kind
        call_resp = self.client.get(self.list_url, {"kind": "Call"})
        assert call_resp.status_code == status.HTTP_200_OK
        assert len(call_resp.json()["results"]) == 1
        assert call_resp.json()["results"][0]["customer"] == "St. Jude School"

        # Filter by customer code
        cust_resp = self.client.get(self.list_url, {"customer": "CUST-ACT-2"})
        assert cust_resp.status_code == status.HTTP_200_OK
        assert len(cust_resp.json()["results"]) == 1
        assert "INV-ACT-2" in cust_resp.json()["results"][0]["text"]

    def test_permissions_and_export(self):
        self.client.force_authenticate(user=self.no_access_user)
        assert self.client.get(self.list_url).status_code == status.HTTP_403_FORBIDDEN

        self.client.force_authenticate(user=self.crm_user)
        exp_resp = self.client.get(self.export_url, {"format": "csv"})
        assert exp_resp.status_code == status.HTTP_200_OK
        assert b"St. Jude School" in exp_resp.content
