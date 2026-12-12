"""
Tests for Account query optimization and N+1 elimination in Chart of Accounts.
Verifies balance mathematical accuracy, draft-filtering, and query-count bounds.
"""

from decimal import Decimal
import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import Role, User
from apps.finance.models import (
    Account,
    AccountingPeriod,
    FiscalYear,
    JournalEntry,
    JournalEntryLine,
)
from apps.finance.serializers import AccountSerializer


@pytest.mark.django_db
class TestAccountQueryOptimization:
    """Test suite verifying Account query count optimization and financial balance accuracy."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.api_client = APIClient()

        # Role with full Accounting permissions
        self.role = Role.objects.create(
            name="Finance Lead",
            matrix={
                "Accounting": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                }
            },
        )
        self.user = User.objects.create_user(
            email="cfo@zamirzac.com",
            name="CFO Officer",
            password="SecurePassword123!",
            role=self.role,
        )
        self.api_client.force_authenticate(user=self.user)

        # Fiscal Year and Period
        self.fy = FiscalYear.objects.create(
            code="FY2026-27-OPT",
            name="FY 2026-2027",
            start_date="2026-04-01",
            end_date="2027-03-31",
            is_closed=False,
        )
        self.period = AccountingPeriod.objects.create(
            fiscal_year=self.fy,
            period_number=1,
            name="Apr-2026-OPT",
            start_date="2026-04-01",
            end_date="2026-04-30",
            is_locked=False,
        )

        # 1. Asset Account (Debit Normal, with opening balance)
        self.bank_acc = Account.objects.create(
            code="1110-OPT",
            name="HDFC Operating Account",
            account_type="Assets",
            is_group=False,
            opening_balance=Decimal("10000.00"),
        )

        # 2. Income Account (Credit Normal, zero opening)
        self.revenue_acc = Account.objects.create(
            code="4110-OPT",
            name="Card Printing Sales",
            account_type="Income",
            is_group=False,
            opening_balance=Decimal("0.00"),
        )

        # 3. Expense Account (Debit Normal, zero opening)
        self.expense_acc = Account.objects.create(
            code="5110-OPT",
            name="Raw Material Consumed",
            account_type="Expenses",
            is_group=False,
            opening_balance=Decimal("0.00"),
        )

        # 4. Liability Account (Credit Normal, zero opening)
        self.payable_acc = Account.objects.create(
            code="2110-OPT",
            name="Accounts Payable",
            account_type="Liabilities",
            is_group=False,
            opening_balance=Decimal("0.00"),
        )

        # 5. Group Account (Heading account)
        self.group_acc = Account.objects.create(
            code="1000-OPT",
            name="Current Assets Group",
            account_type="Assets",
            is_group=True,
            opening_balance=Decimal("50000.00"),
        )

        # 6. Zero-line account
        self.idle_acc = Account.objects.create(
            code="1120-OPT",
            name="Petty Cash Safe",
            account_type="Assets",
            is_group=False,
            opening_balance=Decimal("250.00"),
        )

        # Create Posted Journal Entry:
        # Bank (Asset) +5000 Dr, Revenue (Income) +5000 Cr
        self.je_posted = JournalEntry.objects.create(
            entry_number="JV-OPT-001",
            entry_type="Journal",
            date="2026-04-10",
            fiscal_year=self.fy,
            accounting_period=self.period,
            status="Posted",
        )
        JournalEntryLine.objects.create(
            journal_entry=self.je_posted,
            line_number=1,
            account=self.bank_acc,
            debit_amount=Decimal("5000.00"),
            credit_amount=Decimal("0.00"),
        )
        JournalEntryLine.objects.create(
            journal_entry=self.je_posted,
            line_number=2,
            account=self.revenue_acc,
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("5000.00"),
        )

        # Create Second Posted Journal Entry:
        # Expense +1200 Dr, Accounts Payable +1200 Cr
        self.je_posted_2 = JournalEntry.objects.create(
            entry_number="JV-OPT-002",
            entry_type="Journal",
            date="2026-04-12",
            fiscal_year=self.fy,
            accounting_period=self.period,
            status="Posted",
        )
        JournalEntryLine.objects.create(
            journal_entry=self.je_posted_2,
            line_number=1,
            account=self.expense_acc,
            debit_amount=Decimal("1200.00"),
            credit_amount=Decimal("0.00"),
        )
        JournalEntryLine.objects.create(
            journal_entry=self.je_posted_2,
            line_number=2,
            account=self.payable_acc,
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("1200.00"),
        )

        # Create DRAFT Journal Entry (must NOT affect current_balance):
        # Bank +999999 Dr, Revenue +999999 Cr
        self.je_draft = JournalEntry.objects.create(
            entry_number="JV-OPT-DRAFT",
            entry_type="Journal",
            date="2026-04-15",
            fiscal_year=self.fy,
            accounting_period=self.period,
            status="Draft",
        )
        JournalEntryLine.objects.create(
            journal_entry=self.je_draft,
            line_number=1,
            account=self.bank_acc,
            debit_amount=Decimal("999999.00"),
            credit_amount=Decimal("0.00"),
        )
        JournalEntryLine.objects.create(
            journal_entry=self.je_draft,
            line_number=2,
            account=self.revenue_acc,
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("999999.00"),
        )

    def test_balance_accuracy_debit_and_credit_normal(self):
        """
        Verifies balance accuracy for debit-normal, credit-normal, group, and zero-line accounts.
        Draft entries must be strictly excluded.
        """
        qs = Account.objects.filter(code__endswith="-OPT").with_balances()
        acc_dict = {a.code: a for a in qs}

        # Bank Account: Asset (Debit normal). Opening 10000 + 5000 Dr = 15000.00
        bank_ser = AccountSerializer(acc_dict["1110-OPT"]).data
        assert bank_ser["current_balance"] == 15000.0

        # Revenue Account: Income (Credit normal). Opening 0 + 5000 Cr = 5000.00
        rev_ser = AccountSerializer(acc_dict["4110-OPT"]).data
        assert rev_ser["current_balance"] == 5000.0

        # Expense Account: Expense (Debit normal). Opening 0 + 1200 Dr = 1200.00
        exp_ser = AccountSerializer(acc_dict["5110-OPT"]).data
        assert exp_ser["current_balance"] == 1200.0

        # Payable Account: Liability (Credit normal). Opening 0 + 1200 Cr = 1200.00
        pay_ser = AccountSerializer(acc_dict["2110-OPT"]).data
        assert pay_ser["current_balance"] == 1200.0

        # Group Account: returns opening_balance
        grp_ser = AccountSerializer(acc_dict["1000-OPT"]).data
        assert grp_ser["current_balance"] == 50000.0

        # Idle Account: zero lines -> returns opening_balance
        idle_ser = AccountSerializer(acc_dict["1120-OPT"]).data
        assert idle_ser["current_balance"] == 250.0

    def test_standalone_serializer_fallback(self):
        """
        Verifies that serializing an unannotated Account instance falls back to on-demand queries
        and produces the exact same expected balances.
        """
        unannotated_bank = Account.objects.get(code="1110-OPT")
        # Ensure it has no annotated_dr attribute
        assert not hasattr(unannotated_bank, "annotated_dr")
        ser = AccountSerializer(unannotated_bank).data
        assert ser["current_balance"] == 15000.0

    def test_query_count_constant_scaling(self, django_assert_num_queries):
        """
        Verifies that Account list endpoint executes a bounded, constant number of queries
        and does NOT scale linearly with the number of accounts.
        """
        # Create 15 additional test accounts to measure scaling
        for i in range(15):
            Account.objects.create(
                code=f"199{i:02d}-OPT",
                name=f"Bulk Scale Account {i}",
                account_type="Assets",
                opening_balance=Decimal("100.00"),
            )

        url = reverse("account-list") + "?q=OPT"
        
        # In a naive N+1 implementation, 20 accounts = 20 * 2 = 40+ queries.
        # With with_balances() and select_related('parent'):
        # Exactly 2 queries: 1 count query + 1 list query with subqueries!
        with django_assert_num_queries(2):
            response = self.api_client.get(url)
            assert response.status_code == status.HTTP_200_OK
            assert len(response.data.get("results", [])) >= 20
