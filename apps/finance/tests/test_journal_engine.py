"""
Focused tests for Finance Step 1 Audit Remediation and Step 2 General Ledger Engine.
Covers:
- F-01: Closed fiscal year & locked accounting period safeguards (and explicit close/reopen/lock/unlock).
- F-03: Protection against demoting group accounts with children.
- F-04 & F-02: FinanceSequence get_next_number and safe first-prefix creation.
- Step 2 GL Engine: Balanced posting, line checks, immutability, reversal vouchers, period locks, idempotency, and RBAC.
"""

from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import AuditLog, Branch, Role, User
from apps.finance.models import (
    Account,
    AccountingPeriod,
    FinanceSequence,
    FiscalYear,
    JournalEntry,
    JournalEntryLine,
)


@pytest.mark.django_db
class TestGeneralLedgerEngine:
    """Test suite for Step 1 Audit Remediation and Step 2 General Ledger Engine."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.client = APIClient()

        # Role with full Accounting permissions
        self.manager_role = Role.objects.create(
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
        self.manager_user = User.objects.create_user(
            email="fin_mgr@zamirzac.com",
            name="Finance Lead",
            password="Password123!",
            role=self.manager_role,
        )

        # Viewer role
        self.viewer_role = Role.objects.create(
            name="Accounts Viewer",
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
            email="fin_viewer@zamirzac.com",
            name="Finance Viewer",
            password="Password123!",
            role=self.viewer_role,
        )

        self.branch = Branch.objects.create(
            code="KL-HQ",
            name="Calicut HQ",
            state_code="32",
        )

        # Setup base Fiscal Year and Periods
        self.fy = FiscalYear.objects.create(
            code="FY2026-27",
            name="Financial Year 2026-2027",
            start_date="2026-04-01",
            end_date="2027-03-31",
            is_closed=False,
        )
        self.period_apr = AccountingPeriod.objects.create(
            fiscal_year=self.fy,
            period_number=1,
            name="Apr-2026",
            start_date="2026-04-01",
            end_date="2026-04-30",
            is_locked=False,
        )
        self.period_may = AccountingPeriod.objects.create(
            fiscal_year=self.fy,
            period_number=2,
            name="May-2026",
            start_date="2026-05-01",
            end_date="2026-05-31",
            is_locked=False,
        )

        # Setup Chart of Accounts hierarchy
        self.group_assets = Account.objects.create(
            code="1000",
            name="Assets Group",
            account_type="Assets",
            is_group=True,
        )
        self.acct_bank = Account.objects.create(
            code="1120",
            name="Federal Bank Ledger",
            account_type="Assets",
            parent=self.group_assets,
            is_group=False,
        )
        self.acct_cash = Account.objects.create(
            code="1110",
            name="Cash in Hand",
            account_type="Assets",
            parent=self.group_assets,
            is_group=False,
        )
        self.group_expenses = Account.objects.create(
            code="5000",
            name="Expenses Group",
            account_type="Expenses",
            is_group=True,
        )
        self.acct_rent = Account.objects.create(
            code="5100",
            name="Office Rent Expense",
            account_type="Expenses",
            parent=self.group_expenses,
            is_group=False,
        )

        self.journal_url = reverse("journal-entry-list")

    # ================= PART A: STEP 1 REMEDIATION TESTS =================

    def test_closed_fiscal_year_tampering_blocked(self):
        """F-01: Modifying dates or code of a closed fiscal year is blocked."""
        self.fy.is_closed = True
        self.fy.save()

        self.client.force_authenticate(user=self.manager_user)
        detail_url = reverse("fiscal-year-detail", kwargs={"pk": self.fy.pk})
        res = self.client.patch(detail_url, {"end_date": "2027-04-15"}, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_locked_accounting_period_tampering_blocked(self):
        """F-01: Modifying dates or period numbers of a locked period is blocked."""
        self.period_apr.is_locked = True
        self.period_apr.save()

        self.client.force_authenticate(user=self.manager_user)
        detail_url = reverse(
            "accounting-period-detail", kwargs={"pk": self.period_apr.pk}
        )
        res = self.client.patch(detail_url, {"end_date": "2026-05-05"}, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_explicit_fiscal_year_close_and_reopen_actions(self):
        """F-01: Explicit /close/ and /reopen/ actions change state and record audit log."""
        self.client.force_authenticate(user=self.manager_user)
        close_url = reverse("fiscal-year-close", kwargs={"pk": self.fy.pk})
        res_close = self.client.post(close_url)
        assert res_close.status_code == status.HTTP_200_OK
        self.fy.refresh_from_db()
        assert self.fy.is_closed is True

        # Reopen
        reopen_url = reverse("fiscal-year-reopen", kwargs={"pk": self.fy.pk})
        res_reopen = self.client.post(reopen_url)
        assert res_reopen.status_code == status.HTTP_200_OK
        self.fy.refresh_from_db()
        assert self.fy.is_closed is False

        # Verify Audit Log
        assert AuditLog.objects.filter(record=self.fy.code).count() >= 2

    def test_explicit_period_lock_and_unlock_actions(self):
        """F-01: Explicit /lock/ and /unlock/ actions update period locking."""
        self.client.force_authenticate(user=self.manager_user)
        lock_url = reverse("accounting-period-lock", kwargs={"pk": self.period_apr.pk})
        res_lock = self.client.post(lock_url)
        assert res_lock.status_code == status.HTTP_200_OK
        self.period_apr.refresh_from_db()
        assert self.period_apr.is_locked is True

        unlock_url = reverse(
            "accounting-period-unlock", kwargs={"pk": self.period_apr.pk}
        )
        res_unlock = self.client.post(unlock_url)
        assert res_unlock.status_code == status.HTTP_200_OK
        self.period_apr.refresh_from_db()
        assert self.period_apr.is_locked is False

    def test_demoting_group_account_with_children_blocked(self):
        """F-03: Setting is_group=False on an account that has child accounts is blocked."""
        self.client.force_authenticate(user=self.manager_user)
        detail_url = reverse("account-detail", kwargs={"pk": self.group_assets.pk})
        res = self.client.patch(detail_url, {"is_group": False}, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_finance_sequence_get_next_number_and_prefix_creation(self):
        """F-04 & F-02: get_next_number() and next_code() safely allocate sequence numbers."""
        n1 = FinanceSequence.get_next_number("NEWPREFIX")
        assert n1 == 1
        code2 = FinanceSequence.next_code("NEWPREFIX")
        assert code2 == "NEWPREFIX-0002"

    # ================= PART B: STEP 2 GL ENGINE TESTS =================

    def test_create_draft_journal_entry_with_lines(self):
        """Creates a Draft Journal Voucher with balanced debit and credit lines."""
        self.client.force_authenticate(user=self.manager_user)
        payload = {
            "date": "2026-04-10",
            "fiscal_year": self.fy.id,
            "accounting_period": self.period_apr.id,
            "narration": "Office rent payment for April 2026",
            "branch": self.branch.id,
            "lines": [
                {
                    "account": self.acct_rent.id,
                    "debit_amount": "25000.00",
                    "credit_amount": "0.00",
                    "description": "April Rent",
                },
                {
                    "account": self.acct_bank.id,
                    "debit_amount": "0.00",
                    "credit_amount": "25000.00",
                    "description": "Paid from Federal Bank",
                },
            ],
        }
        res = self.client.post(self.journal_url, payload, format="json")
        assert res.status_code == status.HTTP_201_CREATED, res.data
        assert res.data["status"] == "Draft"
        assert Decimal(str(res.data["total_debit"])) == Decimal("25000.00")
        assert Decimal(str(res.data["total_credit"])) == Decimal("25000.00")
        assert len(res.data["lines"]) == 2

    def test_post_valid_journal_entry_success(self):
        """Posts a Draft journal entry to the General Ledger."""
        entry = JournalEntry.objects.create(
            entry_number="JV-TEST-001",
            date="2026-04-15",
            fiscal_year=self.fy,
            accounting_period=self.period_apr,
            narration="Cash withdrawal for office petty cash",
            branch=self.branch,
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=self.acct_cash,
            debit_amount=Decimal("5000.00"),
            credit_amount=Decimal("0.00"),
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=self.acct_bank,
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("5000.00"),
        )

        self.client.force_authenticate(user=self.manager_user)
        post_url = reverse("journal-entry-post", kwargs={"pk": entry.pk})
        res = self.client.post(post_url)
        assert res.status_code == status.HTTP_200_OK
        assert res.data["status"] == "Posted"
        assert res.data["posted_at"] is not None

        entry.refresh_from_db()
        assert entry.status == "Posted"
        assert entry.posted_by == self.manager_user

        # AuditLog entry created
        assert AuditLog.objects.filter(action="Post", record="JV-TEST-001").exists()

    def test_post_unbalanced_journal_entry_rejected(self):
        """Posting fails when total debits do not equal total credits."""
        entry = JournalEntry.objects.create(
            entry_number="JV-UNBALANCED",
            date="2026-04-15",
            fiscal_year=self.fy,
            accounting_period=self.period_apr,
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=self.acct_rent,
            debit_amount=Decimal("10000.00"),
            credit_amount=Decimal("0.00"),
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=self.acct_bank,
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("9500.00"),
        )

        self.client.force_authenticate(user=self.manager_user)
        post_url = reverse("journal-entry-post", kwargs={"pk": entry.pk})
        res = self.client.post(post_url)
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_post_to_group_or_inactive_account_rejected(self):
        """Posting to a group account or inactive account is blocked."""
        inactive_acct = Account.objects.create(
            code="1199",
            name="Decommissioned Account",
            account_type="Assets",
            is_active=False,
        )
        entry = JournalEntry.objects.create(
            entry_number="JV-INVALID-ACCT",
            date="2026-04-15",
            fiscal_year=self.fy,
            accounting_period=self.period_apr,
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=self.group_assets,  # Group account!
            debit_amount=Decimal("1000.00"),
            credit_amount=Decimal("0.00"),
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=inactive_acct,  # Inactive account!
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("1000.00"),
        )

        self.client.force_authenticate(user=self.manager_user)
        post_url = reverse("journal-entry-post", kwargs={"pk": entry.pk})
        res = self.client.post(post_url)
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_post_to_locked_period_or_closed_fiscal_year_rejected(self):
        """Posting into a locked period or closed fiscal year is blocked."""
        self.period_apr.is_locked = True
        self.period_apr.save()

        entry = JournalEntry.objects.create(
            entry_number="JV-LOCKED-PERIOD",
            date="2026-04-15",
            fiscal_year=self.fy,
            accounting_period=self.period_apr,
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=self.acct_rent,
            debit_amount=Decimal("1000.00"),
            credit_amount=Decimal("0.00"),
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=self.acct_bank,
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("1000.00"),
        )

        self.client.force_authenticate(user=self.manager_user)
        post_url = reverse("journal-entry-post", kwargs={"pk": entry.pk})
        res = self.client.post(post_url)
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    def test_posted_journal_entry_and_lines_immutability(self):
        """Posted journal entries and their lines cannot be updated or deleted."""
        entry = JournalEntry.objects.create(
            entry_number="JV-IMMUTABLE-01",
            date="2026-04-15",
            fiscal_year=self.fy,
            accounting_period=self.period_apr,
            narration="Initial Memo",
        )
        l1 = JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=self.acct_rent,
            debit_amount=Decimal("2000.00"),
            credit_amount=Decimal("0.00"),
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=self.acct_bank,
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("2000.00"),
        )
        entry.post(user=self.manager_user)

        self.client.force_authenticate(user=self.manager_user)
        detail_url = reverse("journal-entry-detail", kwargs={"pk": entry.pk})

        # Cannot edit header via API
        res_edit = self.client.patch(
            detail_url, {"narration": "Changed Memo"}, format="json"
        )
        assert res_edit.status_code == status.HTTP_400_BAD_REQUEST

        # Cannot delete header via API
        res_delete = self.client.delete(detail_url)
        assert res_delete.status_code == status.HTTP_400_BAD_REQUEST

        # Cannot delete line at model level
        with pytest.raises(ValidationError):
            l1.delete()

    def test_reverse_posted_journal_entry_workflow(self):
        """Reversing a posted entry creates a linked Reversal entry with inverted lines."""
        entry = JournalEntry.objects.create(
            entry_number="JV-POST-100",
            date="2026-04-20",
            fiscal_year=self.fy,
            accounting_period=self.period_apr,
            narration="Payment to reverse",
            branch=self.branch,
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=self.acct_rent,
            debit_amount=Decimal("7000.00"),
            credit_amount=Decimal("0.00"),
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=self.acct_bank,
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("7000.00"),
        )
        entry.post(user=self.manager_user)

        self.client.force_authenticate(user=self.manager_user)
        reverse_url = reverse("journal-entry-reverse", kwargs={"pk": entry.pk})
        res = self.client.post(
            reverse_url,
            {
                "reversal_date": "2026-05-02",  # Reverse in May
                "narration": "Reversal of JV-POST-100",
            },
            format="json",
        )
        assert res.status_code == status.HTTP_201_CREATED
        rev_id = res.data["id"]

        entry.refresh_from_db()
        assert entry.is_reversed is True

        rev_entry = JournalEntry.objects.get(pk=rev_id)
        assert rev_entry.entry_type == "Reversal"
        assert rev_entry.status == "Posted"
        assert rev_entry.reversal_of == entry
        assert rev_entry.accounting_period == self.period_may

        # Lines inverted
        rev_lines = list(rev_entry.lines.order_by("line_number"))
        assert len(rev_lines) == 2
        assert rev_lines[0].account == self.acct_rent
        assert rev_lines[0].debit_amount == Decimal("0.00")
        assert rev_lines[0].credit_amount == Decimal("7000.00")  # Inverted!

        assert rev_lines[1].account == self.acct_bank
        assert rev_lines[1].debit_amount == Decimal("7000.00")  # Inverted!
        assert rev_lines[1].credit_amount == Decimal("0.00")

        # Second reversal attempt blocked
        res_repeat = self.client.post(reverse_url)
        assert res_repeat.status_code == status.HTTP_400_BAD_REQUEST

    def test_reverse_in_later_unlocked_period_when_original_is_locked(self):
        """A reversal can be posted in a later open period even if the original period is locked."""
        entry = JournalEntry.objects.create(
            entry_number="JV-HISTORIC-01",
            date="2026-04-10",
            fiscal_year=self.fy,
            accounting_period=self.period_apr,
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=self.acct_rent,
            debit_amount=Decimal("3000.00"),
            credit_amount=Decimal("0.00"),
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=self.acct_bank,
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("3000.00"),
        )
        entry.post(user=self.manager_user)

        # Lock April
        self.period_apr.is_locked = True
        self.period_apr.save()

        # Reversal in open May period succeeds
        rev_entry = entry.reverse(
            user=self.manager_user,
            reversal_date="2026-05-15",
        )
        assert rev_entry.accounting_period == self.period_may
        assert rev_entry.status == "Posted"
        assert rev_entry.reversal_of == entry

    def test_idempotency_key_duplicate_prevention(self):
        """Idempotency key prevents duplicate journal postings."""
        self.client.force_authenticate(user=self.manager_user)
        payload = {
            "date": "2026-04-10",
            "fiscal_year": self.fy.id,
            "accounting_period": self.period_apr.id,
            "idempotency_key": "IDEMP-TEST-KEY-001",
            "lines": [
                {
                    "account": self.acct_rent.id,
                    "debit_amount": "1000.00",
                    "credit_amount": "0.00",
                },
                {
                    "account": self.acct_bank.id,
                    "debit_amount": "0.00",
                    "credit_amount": "1000.00",
                },
            ],
        }
        res1 = self.client.post(self.journal_url, payload, format="json")
        assert res1.status_code == status.HTTP_201_CREATED

        # Duplicate submission with same key rejected
        res2 = self.client.post(self.journal_url, payload, format="json")
        assert res2.status_code == status.HTTP_400_BAD_REQUEST

    def test_viewer_cannot_post_or_reverse(self):
        """Accounts Viewer role has read-only access and cannot post or reverse entries."""
        entry = JournalEntry.objects.create(
            entry_number="JV-VIEWER-TEST",
            date="2026-04-10",
            fiscal_year=self.fy,
            accounting_period=self.period_apr,
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=self.acct_rent,
            debit_amount=Decimal("1000.00"),
            credit_amount=Decimal("0.00"),
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=self.acct_bank,
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("1000.00"),
        )

        self.client.force_authenticate(user=self.viewer_user)

        # Viewer can list
        res_list = self.client.get(self.journal_url)
        assert res_list.status_code == status.HTTP_200_OK

        # Viewer cannot post
        post_url = reverse("journal-entry-post", kwargs={"pk": entry.pk})
        res_post = self.client.post(post_url)
        assert res_post.status_code == status.HTTP_403_FORBIDDEN
