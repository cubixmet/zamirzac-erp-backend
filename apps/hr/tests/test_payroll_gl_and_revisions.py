"""
Tests for Payroll GL posting + money source, TravelClaim TA sync, Payslip email,
SalaryRevision history, and protected Branch deletion.
"""

from datetime import date
from decimal import Decimal
import pytest
from django.core import mail
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure, WarehouseStock
from apps.core.models import Branch, Role, User
from apps.finance.models import Account, JournalEntry
from apps.hr.models import (
    Department,
    Designation,
    Employee,
    PayrollRun,
    PayrollSlip,
    SalaryRevision,
    TravelClaim,
)


@pytest.mark.django_db
class TestPayrollGLAndLocations:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.client = APIClient()
        self.admin_role = Role.objects.create(
            name="Owner Admin",
            matrix={
                "Payroll": {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True, "Export": True},
                "Employees": {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True},
                "Attendance": {"View": True, "Create": True, "Edit": True, "Delete": True},
                "Settings": {"View": True, "Create": True, "Edit": True, "Delete": True},
            },
        )
        self.user = User.objects.create_superuser(
            email="owner-pay@zamirzac.com",
            name="Owner",
            password="Password123!",
            role=self.admin_role,
        )
        self.client.force_authenticate(user=self.user)

        self.bank_acct = Account.objects.create(
            code="1120",
            name="Federal Bank Current",
            account_type="Assets",
            opening_balance=Decimal("200000.00"),
        )
        self.dept = Department.objects.create(name="Sales", code="SLS")
        self.desig = Designation.objects.create(title="Executive", code="EXE")
        self.emp = Employee.objects.create(
            code="EMP-501",
            name="Anoop K",
            email="anoop501@zamirzac.com",
            phone="9846012345",
            department=self.dept,
            designation=self.desig,
            status="Active",
            basic_salary=Decimal("15000.00"),
            hra=Decimal("7500.00"),
            conveyance=Decimal("2500.00"),
            special_allowance=Decimal("5000.00"),
            gross_salary=Decimal("30000.00"),
        )

    def test_payroll_generate_with_travel_and_process_posts_gl(self):
        TravelClaim.objects.create(
            code="TRV-501",
            employee=self.emp,
            claim_date=date(2026, 12, 10),
            from_location="Kochi",
            to_location="Thrissur",
            km=Decimal("50.0"),
            rate_per_km=Decimal("10.00"),
            allowance=Decimal("500.00"),
            status="Approved",
        )

        gen_resp = self.client.post(
            "/api/v1/hr/payroll-runs/generate_monthly/",
            {"month": "December 2026"},
            format="json",
        )
        assert gen_resp.status_code == status.HTTP_200_OK
        run_data = gen_resp.json()
        slip = run_data["slips"][0]
        assert Decimal(str(slip["ta"])) == Decimal("500.00")
        assert Decimal(str(slip["gross"])) == Decimal("30500.00")

        # Advance Draft -> Review -> Approved -> Processed with selected bank GL account
        run_id = run_data["id"]
        self.client.post(f"/api/v1/hr/payroll-runs/{run_id}/advance_status/", {}, format="json")
        self.client.post(f"/api/v1/hr/payroll-runs/{run_id}/advance_status/", {}, format="json")
        proc_resp = self.client.post(
            f"/api/v1/hr/payroll-runs/{run_id}/advance_status/",
            {"payment_account": self.bank_acct.id},
            format="json",
        )
        assert proc_resp.status_code == status.HTTP_200_OK
        proc_data = proc_resp.json()
        assert proc_data["status"] == "Processed"
        assert proc_data["payment_account"] == self.bank_acct.id
        assert proc_data["journal_entry"] is not None

        jv = JournalEntry.objects.get(pk=proc_data["journal_entry"])
        assert jv.status == "Posted"
        assert jv.total_debit == Decimal("30500.00")
        assert jv.total_credit == Decimal("30500.00")

        # Bank balance reduced by Net pay (30500 - 1800 PF - 208 PT = 28492)
        acct_resp = self.client.get(f"/api/v1/finance/accounts/{self.bank_acct.id}/")
        assert acct_resp.status_code == status.HTTP_200_OK
        assert Decimal(str(acct_resp.json()["current_balance"])) == Decimal("200000.00") - Decimal("28492.00")

        # Payslip email endpoint works cleanly
        mail_resp = self.client.post(
            f"/api/v1/hr/payroll-slips/{slip['id']}/send-email/",
            {},
            format="json",
        )
        assert mail_resp.status_code == status.HTTP_200_OK
        assert mail_resp.json()["success"] is True
        assert len(mail.outbox) == 1

    def test_employee_salary_update_records_revision_history(self):
        patch_resp = self.client.patch(
            f"/api/v1/hr/employees/{self.emp.id}/",
            {"basic_salary": "18000.00", "gross_salary": "36000.00"},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_200_OK
        assert SalaryRevision.objects.filter(employee=self.emp).count() == 1

        rev_resp = self.client.get("/api/v1/hr/salary-revisions/")
        assert rev_resp.status_code == status.HTTP_200_OK
        rows = rev_resp.json()["results"]
        assert len(rows) == 1
        assert Decimal(str(rows[0]["previous_gross"])) == Decimal("30000.00")
        assert Decimal(str(rows[0]["new_gross"])) == Decimal("36000.00")

    def test_branch_delete_blocks_when_protected_and_allows_unused(self):
        unused = Branch.objects.create(code="TEMP", name="Temp Office", latitude=Decimal("10.0"), longitude=Decimal("76.0"))
        used = Branch.objects.create(code="MAIN", name="Main Warehouse", latitude=Decimal("10.1"), longitude=Decimal("76.1"))
        uom = UnitOfMeasure.objects.create(code="Nos", name="Numbers")
        cat = Category.objects.create(name="General")
        item = Item.objects.create(code="IT-1", name="Card", item_type="Finished Product", category=cat, uom=uom)
        WarehouseStock.objects.create(item=item, branch=used, quantity=Decimal("5.0000"))

        assert self.client.delete(f"/api/v1/branches/{unused.id}/").status_code == status.HTTP_204_NO_CONTENT
        blocked = self.client.delete(f"/api/v1/branches/{used.id}/")
        assert blocked.status_code == status.HTTP_400_BAD_REQUEST
        assert "Deactivate" in blocked.json()["error"]["message"]

    def test_salary_structure_endpoint_persists_pf_esi_flags_and_updates_payroll(self):
        """PATCH /hr/employees/{id}/salary-structure/ saves pf/esi flags, logs SalaryRevision, and affects generate_monthly."""
        resp = self.client.patch(
            f"/api/v1/hr/employees/{self.emp.id}/salary-structure/",
            {
                "basic_salary": "16000.00",
                "hra": "8000.00",
                "conveyance": "2000.00",
                "special_allowance": "4000.00",
                "gross_salary": "30000.00",
                "pf_applicable": False,
                "esi_applicable": False,
                "revision_reason": "Statutory opt-out",
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK
        self.emp.refresh_from_db()
        assert self.emp.pf_applicable is False
        assert self.emp.esi_applicable is False
        assert self.emp.basic_salary == Decimal("16000.00")
        assert SalaryRevision.objects.filter(employee=self.emp, reason="Statutory opt-out").exists()

        gen_resp = self.client.post(
            "/api/v1/hr/payroll-runs/generate_monthly/",
            {"month": "November 2026"},
            format="json",
        )
        assert gen_resp.status_code == status.HTTP_200_OK
        slip = gen_resp.json()["slips"][0]
        assert Decimal(str(slip["pf"])) == Decimal("0.00")
        assert Decimal(str(slip["esi"])) == Decimal("0.00")
