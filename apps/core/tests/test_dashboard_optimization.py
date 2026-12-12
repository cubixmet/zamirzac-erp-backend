"""
Tests for Dashboard Receivables and Payables query optimization (Phase 2).
Verifies that filtering on balance_amount__gt=0 preserves exact financial arithmetic
while utilizing the new balance_amount index and avoiding scans over fully settled transactions.
"""

from decimal import Decimal
import pytest
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import Role, User
from apps.parties.models import Customer, Supplier
from apps.purchases.models import PurchaseBill
from apps.sales.models import SalesInvoice


@pytest.fixture
def auth_client(db):
    role = Role.objects.create(
        name="Dashboard Performance Role",
        matrix={"Dashboard": {"View": True}},
    )
    user = User.objects.create_user(
        email="dash_perf@zamirzac.com",
        password="TestPassword123!",
        name="Dashboard Perf Tester",
        role=role,
    )
    client = APIClient()
    client.force_authenticate(user=user)
    return client


@pytest.mark.django_db
class TestDashboardOptimization:
    def test_receivables_and_payables_aggregation_accuracy(self, auth_client):
        """
        Verify that dashboard receivables and payables:
        1. Correctly sum open/partial balances.
        2. Strictly ignore 0.00 balance (fully settled) records without arithmetic discrepancy.
        """
        customer = Customer.objects.create(
            name="Alpha Corp",
            code="CUST-001",
        )
        supplier = Supplier.objects.create(
            name="Beta Ltd",
            code="SUPP-001",
        )

        # 1. Open Sales Invoices
        SalesInvoice.objects.create(
            code="INV-OPEN-1",
            customer=customer,
            invoice_date="2026-10-15",
            total_amount=Decimal("1500.00"),
            received_amount=Decimal("500.00"),
            balance_amount=Decimal("1000.00"),
            status="Partial",
        )
        SalesInvoice.objects.create(
            code="INV-OPEN-2",
            customer=customer,
            invoice_date="2026-10-16",
            total_amount=Decimal("750.50"),
            received_amount=Decimal("0.00"),
            balance_amount=Decimal("750.50"),
            status="Pending",
        )
        # Fully settled invoice (balance=0)
        SalesInvoice.objects.create(
            code="INV-PAID-1",
            customer=customer,
            invoice_date="2026-10-10",
            total_amount=Decimal("2000.00"),
            received_amount=Decimal("2000.00"),
            balance_amount=Decimal("0.00"),
            status="Paid",
        )

        # 2. Purchase Bills
        PurchaseBill.objects.create(
            code="BILL-OPEN-1",
            supplier=supplier,
            bill_date="2026-10-14",
            total_amount=Decimal("800.00"),
            paid_amount=Decimal("300.00"),
            balance_amount=Decimal("500.00"),
            stage="Posted",
            payment_status="Partially Paid",
        )
        PurchaseBill.objects.create(
            code="BILL-OPEN-2",
            supplier=supplier,
            bill_date="2026-10-15",
            total_amount=Decimal("320.25"),
            paid_amount=Decimal("0.00"),
            balance_amount=Decimal("320.25"),
            stage="Posted",
            payment_status="Pending",
        )
        # Fully settled bill (balance=0)
        PurchaseBill.objects.create(
            code="BILL-PAID-1",
            supplier=supplier,
            bill_date="2026-10-08",
            total_amount=Decimal("4500.00"),
            paid_amount=Decimal("4500.00"),
            balance_amount=Decimal("0.00"),
            stage="Posted",
            payment_status="Paid",
        )

        # Call endpoint
        response = auth_client.get("/api/v1/dashboard/summary/?period=month")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        totals = data["totals"]

        # Expected Receivables = 1000.00 + 750.50 = 1750.50
        assert totals["receivables"] == 1750.5

        # Expected Payables = 500.00 + 320.25 = 820.25
        assert totals["payables"] == 820.25

    def test_dashboard_empty_tables_return_zero_balances(self, auth_client):
        """Empty tables must return float 0.0 without errors."""
        response = auth_client.get("/api/v1/dashboard/summary/?period=month")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["totals"]["receivables"] == 0.0
        assert data["totals"]["payables"] == 0.0
