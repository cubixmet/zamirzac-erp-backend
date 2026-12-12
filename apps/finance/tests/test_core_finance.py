"""
Focused tests for Finance Step 1: Core Financial Infrastructure.
Covers FinanceSequence, FiscalYear, AccountingPeriod, Account (Chart of Accounts),
BankAccount, CashAccount, referential integrity, and permissions.
"""

from decimal import Decimal

import pytest
from django.db.models import ProtectedError
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import Branch, Role, User
from apps.finance.models import (
    Account,
    AccountingPeriod,
    BankAccount,
    CashAccount,
    FinanceSequence,
    FiscalYear,
)


@pytest.mark.django_db
class TestFinanceCoreInfrastructure:
    """Test suite for Finance Step 1 models and APIs."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.client = APIClient()

        # Role with Accounting permissions
        self.acct_manager_role = Role.objects.create(
            name="Accounts Manager",
            matrix={
                "Accounting": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                }
            },
        )
        self.acct_user = User.objects.create_user(
            email="acct_mgr@zamirzac.com",
            name="Finance Lead",
            password="Password123!",
            role=self.acct_manager_role,
        )

        # Viewer role
        self.viewer_role = Role.objects.create(
            name="Finance Viewer",
            matrix={
                "Accounting": {
                    "View": True,
                    "Create": False,
                    "Edit": False,
                    "Delete": False,
                }
            },
        )
        self.viewer_user = User.objects.create_user(
            email="acct_viewer@zamirzac.com",
            name="Finance Viewer",
            password="Password123!",
            role=self.viewer_role,
        )

        self.branch = Branch.objects.create(
            code="KL-HQ",
            name="Calicut HQ",
            state_code="32",
        )

        self.fy_url = reverse("fiscal-year-list")
        self.period_url = reverse("accounting-period-list")
        self.account_url = reverse("account-list")
        self.bank_url = reverse("bank-account-list")
        self.cash_url = reverse("cash-account-list")

    # ---------------- FinanceSequence Tests ----------------
    def test_finance_sequence_generation(self):
        """Verifies sequential code generation and prefix scoping."""
        c1 = FinanceSequence.next_code("JV")
        c2 = FinanceSequence.next_code("JV")
        c3 = FinanceSequence.next_code("RCT")
        assert c1 == "JV-0001"
        assert c2 == "JV-0002"
        assert c3 == "RCT-0001"

    # ---------------- FiscalYear & AccountingPeriod Tests ----------------
    def test_create_valid_fiscal_year(self):
        """Creates a valid fiscal year via API."""
        self.client.force_authenticate(user=self.acct_user)
        payload = {
            "code": "FY2026-27",
            "name": "Financial Year 2026-2027",
            "start_date": "2026-04-01",
            "end_date": "2027-03-31",
            "is_closed": False,
        }
        res = self.client.post(self.fy_url, payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        assert res.data["code"] == "FY2026-27"
        assert res.data["is_closed"] is False

    def test_invalid_fiscal_year_date_range_rejected(self):
        """End date earlier than or equal to start date is rejected."""
        self.client.force_authenticate(user=self.acct_user)
        payload = {
            "code": "FY-INVALID",
            "start_date": "2026-04-01",
            "end_date": "2026-03-31",
        }
        res = self.client.post(self.fy_url, payload, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_overlapping_fiscal_years_rejected(self):
        """Overlapping fiscal years are rejected."""
        FiscalYear.objects.create(
            code="FY2026-27",
            start_date="2026-04-01",
            end_date="2027-03-31",
        )
        self.client.force_authenticate(user=self.acct_user)
        payload = {
            "code": "FY-OVERLAP",
            "start_date": "2026-10-01",
            "end_date": "2027-09-30",
        }
        res = self.client.post(self.fy_url, payload, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        err = res.data.get("error", {}).get("details", res.data)
        assert "start_date" in err

    def test_create_valid_accounting_period(self):
        """Creates an accounting period within its fiscal year."""
        fy = FiscalYear.objects.create(
            code="FY2026-27",
            start_date="2026-04-01",
            end_date="2027-03-31",
        )
        self.client.force_authenticate(user=self.acct_user)
        payload = {
            "fiscal_year": fy.id,
            "period_number": 1,
            "name": "Apr-2026",
            "start_date": "2026-04-01",
            "end_date": "2026-04-30",
            "is_locked": False,
        }
        res = self.client.post(self.period_url, payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        assert res.data["period_number"] == 1

    def test_period_dates_outside_fiscal_year_rejected(self):
        """Periods outside fiscal year range are rejected."""
        fy = FiscalYear.objects.create(
            code="FY2026-27",
            start_date="2026-04-01",
            end_date="2027-03-31",
        )
        self.client.force_authenticate(user=self.acct_user)
        payload = {
            "fiscal_year": fy.id,
            "period_number": 1,
            "name": "Mar-2026",
            "start_date": "2026-03-01",
            "end_date": "2026-03-31",
        }
        res = self.client.post(self.period_url, payload, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_overlapping_periods_in_same_fiscal_year_rejected(self):
        """Overlapping periods within the same fiscal year are rejected."""
        fy = FiscalYear.objects.create(
            code="FY2026-27",
            start_date="2026-04-01",
            end_date="2027-03-31",
        )
        AccountingPeriod.objects.create(
            fiscal_year=fy,
            period_number=1,
            name="Apr-2026",
            start_date="2026-04-01",
            end_date="2026-04-30",
        )
        self.client.force_authenticate(user=self.acct_user)
        payload = {
            "fiscal_year": fy.id,
            "period_number": 2,
            "name": "MidApr-MidMay",
            "start_date": "2026-04-15",
            "end_date": "2026-05-15",
        }
        res = self.client.post(self.period_url, payload, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    # ---------------- Chart of Accounts Tests ----------------
    def test_create_valid_account_defaults_zero_opening(self):
        """Account initializes with zero opening balance and correct normal balance."""
        self.client.force_authenticate(user=self.acct_user)
        payload = {
            "code": "1000",
            "name": "Assets Group",
            "account_type": "Assets",
            "is_group": True,
        }
        res = self.client.post(self.account_url, payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        assert Decimal(str(res.data["opening_balance"])) == Decimal("0.00")
        assert res.data["normal_balance"] == "Debit"

    def test_self_parent_rejected(self):
        """Setting account as its own parent is rejected."""
        acct = Account.objects.create(
            code="1100",
            name="Current Assets",
            account_type="Assets",
            is_group=True,
        )
        self.client.force_authenticate(user=self.acct_user)
        detail_url = reverse("account-detail", kwargs={"pk": acct.pk})
        res = self.client.patch(detail_url, {"parent": acct.pk}, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_circular_hierarchy_rejected(self):
        """Circular parent-child chains (A -> B -> A) are rejected."""
        g1 = Account.objects.create(
            code="1000",
            name="Assets",
            account_type="Assets",
            is_group=True,
        )
        g2 = Account.objects.create(
            code="1100",
            name="Current Assets",
            account_type="Assets",
            parent=g1,
            is_group=True,
        )
        self.client.force_authenticate(user=self.acct_user)
        detail_url = reverse("account-detail", kwargs={"pk": g1.pk})
        res = self.client.patch(detail_url, {"parent": g2.pk}, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_non_group_parent_rejected(self):
        """A ledger account (is_group=False) cannot be set as a parent."""
        ledger = Account.objects.create(
            code="1110",
            name="Cash in Hand",
            account_type="Assets",
            is_group=False,
        )
        self.client.force_authenticate(user=self.acct_user)
        payload = {
            "code": "1111",
            "name": "Petty Cash",
            "account_type": "Assets",
            "parent": ledger.pk,
            "is_group": False,
        }
        res = self.client.post(self.account_url, payload, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_mismatched_account_type_parent_rejected(self):
        """Parent and child account types must match."""
        asset_group = Account.objects.create(
            code="1000",
            name="Assets",
            account_type="Assets",
            is_group=True,
        )
        self.client.force_authenticate(user=self.acct_user)
        payload = {
            "code": "5100",
            "name": "Purchases",
            "account_type": "Expenses",
            "parent": asset_group.pk,
            "is_group": False,
        }
        res = self.client.post(self.account_url, payload, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_protected_parent_deletion(self):
        """Parent account cannot be deleted while referenced by child accounts."""
        parent = Account.objects.create(
            code="1000",
            name="Assets",
            account_type="Assets",
            is_group=True,
        )
        child = Account.objects.create(
            code="1100",
            name="Current Assets",
            account_type="Assets",
            parent=parent,
            is_group=True,
        )
        assert child.pk is not None
        with pytest.raises(ProtectedError):
            parent.delete()

    # ---------------- Bank & Cash Account Tests ----------------
    def test_create_valid_bank_account(self):
        """Creates a BankAccount mapped to an Asset GL ledger."""
        gl = Account.objects.create(
            code="1120",
            name="Federal Bank GL",
            account_type="Assets",
            is_group=False,
        )
        self.client.force_authenticate(user=self.acct_user)
        payload = {
            "name": "Federal Bank Current",
            "bank_name": "Federal Bank",
            "branch_name": "Marine Drive, Kochi",
            "account_number": "100200300400",
            "ifsc_code": "FDRL0001021",
            "account_type": "Current",
            "gl_account": gl.pk,
            "branch": self.branch.pk,
        }
        res = self.client.post(self.bank_url, payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        assert "account_number" not in res.data
        assert res.data["account_number_masked"] == "•••• •••• 0400"

    def test_bank_account_masking_lifecycle_and_search(self):
        """
        BankAccount API hides raw account_number on create/retrieve/list, preserves it when
        omitted on PATCH/PUT, rejects masked placeholder strings with 400, updates cleanly on
        full replacement, and restricts ?q= account search to exact last-4 digits only.
        """
        gl = Account.objects.create(
            code="1102",
            name="Federal Bank GL Masked",
            account_type="Assets",
            is_group=False,
        )
        self.client.force_authenticate(user=self.acct_user)
        create_res = self.client.post(
            self.bank_url,
            {
                "name": "Federal Mask Test",
                "bank_name": "Federal Bank",
                "branch_name": "Kochi",
                "account_number": "100200300400",
                "ifsc_code": "FDRL0001021",
                "account_type": "Current",
                "gl_account": gl.pk,
                "branch": self.branch.pk,
            },
            format="json",
        )
        assert create_res.status_code == status.HTTP_201_CREATED
        bank_id = create_res.data["id"]
        assert "account_number" not in create_res.data
        assert create_res.data["account_number_masked"] == "•••• •••• 0400"

        # Retrieve & list omit raw account_number
        detail_res = self.client.get(f"{self.bank_url}{bank_id}/")
        assert detail_res.status_code == status.HTTP_200_OK
        assert "account_number" not in detail_res.data
        assert detail_res.data["account_number_masked"] == "•••• •••• 0400"

        list_res = self.client.get(self.bank_url)
        assert list_res.status_code == status.HTTP_200_OK
        rows = list_res.data.get("results", list_res.data)
        row = next(r for r in rows if r["id"] == bank_id)
        assert "account_number" not in row
        assert row["account_number_masked"] == "•••• •••• 0400"

        # PATCH without account_number leaves stored value intact
        patch_res = self.client.patch(
            f"{self.bank_url}{bank_id}/",
            {"branch_name": "Ernakulam"},
            format="json",
        )
        assert patch_res.status_code == status.HTTP_200_OK
        assert BankAccount.objects.get(pk=bank_id).account_number == "100200300400"
        assert patch_res.data["account_number_masked"] == "•••• •••• 0400"

        # PUT without account_number also leaves stored value intact
        put_res = self.client.put(
            f"{self.bank_url}{bank_id}/",
            {
                "name": "Federal Mask Test Updated",
                "bank_name": "Federal Bank",
                "branch_name": "Calicut",
                "ifsc_code": "FDRL0001021",
                "account_type": "Current",
                "gl_account": gl.pk,
                "branch": self.branch.pk,
            },
            format="json",
        )
        assert put_res.status_code == status.HTTP_200_OK
        assert BankAccount.objects.get(pk=bank_id).account_number == "100200300400"

        # PATCH with masked string is rejected with 400 and never overwrites stored value
        for bad_val in ["•••• •••• 0400", "···· 0400", "XXXX0400", "****0400"]:
            bad_res = self.client.patch(
                f"{self.bank_url}{bank_id}/",
                {"account_number": bad_val},
                format="json",
            )
            assert bad_res.status_code == status.HTTP_400_BAD_REQUEST
            details = bad_res.data.get("error", {}).get("details", bad_res.data)
            assert "account_number" in details
            assert BankAccount.objects.get(pk=bank_id).account_number == "100200300400"

        # PATCH with a new full account number updates DB and masked output
        new_res = self.client.patch(
            f"{self.bank_url}{bank_id}/",
            {"account_number": "999888777666"},
            format="json",
        )
        assert new_res.status_code == status.HTTP_200_OK
        assert "account_number" not in new_res.data
        assert new_res.data["account_number_masked"] == "•••• •••• 7666"
        assert BankAccount.objects.get(pk=bank_id).account_number == "999888777666"

        # ?q= search matches exact last 4 digits only (blocks prefix/middle/full enumeration)
        q_last4 = self.client.get(f"{self.bank_url}?q=7666")
        assert q_last4.status_code == status.HTTP_200_OK
        last4_ids = [r["id"] for r in q_last4.data.get("results", q_last4.data)]
        assert bank_id in last4_ids

        for probe in ["9998", "888777", "999888777666", "766", "9"]:
            q_probe = self.client.get(f"{self.bank_url}?q={probe}")
            assert q_probe.status_code == status.HTTP_200_OK
            probe_ids = [r["id"] for r in q_probe.data.get("results", q_probe.data)]
            assert bank_id not in probe_ids

    def test_bank_account_non_asset_or_group_gl_rejected(self):
        """BankAccount cannot link to a non-Asset or group account."""
        self.client.force_authenticate(user=self.acct_user)

        # Non-Asset
        liab_gl = Account.objects.create(
            code="2110",
            name="Creditors",
            account_type="Liabilities",
            is_group=False,
        )
        res_liab = self.client.post(
            self.bank_url,
            {
                "name": "Bank 1",
                "bank_name": "SBI",
                "account_number": "111",
                "gl_account": liab_gl.pk,
            },
            format="json",
        )
        assert res_liab.status_code == status.HTTP_400_BAD_REQUEST

        # Group account
        group_gl = Account.objects.create(
            code="1100",
            name="Bank Group",
            account_type="Assets",
            is_group=True,
        )
        res_group = self.client.post(
            self.bank_url,
            {
                "name": "Bank 2",
                "bank_name": "SBI",
                "account_number": "222",
                "gl_account": group_gl.pk,
            },
            format="json",
        )
        assert res_group.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_valid_cash_account(self):
        """Creates a CashAccount mapped to an Asset GL ledger."""
        gl = Account.objects.create(
            code="1110",
            name="Cash GL",
            account_type="Assets",
            is_group=False,
        )
        self.client.force_authenticate(user=self.acct_user)
        payload = {
            "name": "Main Cash — Calicut HQ",
            "custodian": "Anoop Krishnan",
            "gl_account": gl.pk,
            "branch": self.branch.pk,
        }
        res = self.client.post(self.cash_url, payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED
        assert res.data["name"] == "Main Cash — Calicut HQ"

    def test_protected_gl_account_deletion(self):
        """GL account linked to BankAccount or CashAccount cannot be deleted."""
        gl = Account.objects.create(
            code="1120",
            name="Bank GL",
            account_type="Assets",
            is_group=False,
        )
        bank = BankAccount.objects.create(
            name="SBI Bank",
            bank_name="State Bank of India",
            account_number="SBIN-0992",
            gl_account=gl,
        )
        assert bank.pk is not None
        with pytest.raises(ProtectedError):
            gl.delete()

        bank.delete()

        cash = CashAccount.objects.create(
            name="Petty Cash Box",
            gl_account=gl,
        )
        assert cash.pk is not None
        with pytest.raises(ProtectedError):
            gl.delete()

    # ---------------- Permissions & RBAC Tests ----------------
    def test_viewer_cannot_create_or_modify_finance_entities(self):
        """Viewer role has read-only access and cannot perform writes."""
        self.client.force_authenticate(user=self.viewer_user)

        # Can list
        res_list = self.client.get(self.account_url)
        assert res_list.status_code == status.HTTP_200_OK

        # Cannot create
        payload = {
            "code": "1999",
            "name": "Test Asset",
            "account_type": "Assets",
        }
        res_create = self.client.post(self.account_url, payload, format="json")
        assert res_create.status_code == status.HTTP_403_FORBIDDEN

    def test_unauthenticated_request_rejected(self):
        """Unauthenticated request is rejected with 401."""
        res = self.client.get(self.account_url)
        assert res.status_code == status.HTTP_401_UNAUTHORIZED
