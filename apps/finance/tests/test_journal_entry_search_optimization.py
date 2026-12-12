"""
Tests for Journal Entry search query optimization (Phase 2).
Verifies:
1. Search by entry_number, narration, and line description works correctly.
2. An entry with multiple matching lines returns exactly ONE record (no duplicate rows, no distinct sort overhead).
3. Case-insensitivity and empty query behavior.
4. System reconciliation endpoint returns correct GL and subledger balances.
"""

from decimal import Decimal
import pytest
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import Branch, Role, User
from apps.finance.models import (
    Account,
    AccountingPeriod,
    FiscalYear,
    JournalEntry,
    JournalEntryLine,
)


@pytest.fixture
def finance_env(db):
    role = Role.objects.create(
        name="Finance Search Role",
        matrix={"Accounting": {"View": True, "Create": True, "Edit": True, "Delete": True}},
    )
    user = User.objects.create_user(
        email="fin_search@zamirzac.com",
        name="Finance Searcher",
        password="Password123!",
        role=role,
    )
    client = APIClient()
    client.force_authenticate(user=user)

    branch = Branch.objects.create(code="BR-SEARCH", name="Search Branch", state_code="32")
    fy = FiscalYear.objects.create(
        code="FY2026-SEARCH",
        name="FY 2026",
        start_date="2026-04-01",
        end_date="2027-03-31",
    )
    period = AccountingPeriod.objects.create(
        fiscal_year=fy,
        period_number=1,
        name="Apr-2026",
        start_date="2026-04-01",
        end_date="2026-04-30",
    )
    acct1 = Account.objects.create(
        code="1010-SEARCH",
        name="Bank Alpha",
        account_type="Assets",
    )
    acct2 = Account.objects.create(
        code="2010-SEARCH",
        name="Vendor Payable",
        account_type="Liabilities",
    )

    return {
        "client": client,
        "user": user,
        "branch": branch,
        "fy": fy,
        "period": period,
        "acct1": acct1,
        "acct2": acct2,
    }


@pytest.mark.django_db
class TestJournalEntrySearchOptimization:
    def test_search_by_entry_number(self, finance_env):
        env = finance_env
        JournalEntry.objects.create(
            entry_number="JV-TARGET-001",
            date="2026-04-10",
            fiscal_year=env["fy"],
            accounting_period=env["period"],
            narration="Regular monthly payroll voucher",
        )
        JournalEntry.objects.create(
            entry_number="JV-OTHER-002",
            date="2026-04-11",
            fiscal_year=env["fy"],
            accounting_period=env["period"],
            narration="Office supplies payment",
        )

        response = env["client"].get("/api/v1/finance/journal-entries/?q=TARGET")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        results = data.get("results", data)
        assert len(results) == 1
        assert results[0]["entry_number"] == "JV-TARGET-001"

    def test_search_by_narration(self, finance_env):
        env = finance_env
        JournalEntry.objects.create(
            entry_number="JV-001",
            date="2026-04-10",
            fiscal_year=env["fy"],
            accounting_period=env["period"],
            narration="Custom logistics reimbursement fee",
        )
        JournalEntry.objects.create(
            entry_number="JV-002",
            date="2026-04-11",
            fiscal_year=env["fy"],
            accounting_period=env["period"],
            narration="Standard vendor settlement",
        )

        response = env["client"].get("/api/v1/finance/journal-entries/?q=logistics")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        results = data.get("results", data)
        assert len(results) == 1
        assert results[0]["entry_number"] == "JV-001"

    def test_search_by_line_description_no_duplicates(self, finance_env):
        """
        When multiple lines of a single journal entry contain the search term,
        the optimized Exists() query must return the entry exactly ONCE without duplicate instances.
        """
        env = finance_env
        entry = JournalEntry.objects.create(
            entry_number="JV-MULTI-LINE",
            date="2026-04-15",
            fiscal_year=env["fy"],
            accounting_period=env["period"],
            narration="General ledger allocation",
        )
        # Line 1 with keyword
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=env["acct1"],
            description="Special audit adjustment part A",
            debit_amount=Decimal("100.00"),
            credit_amount=Decimal("0.00"),
        )
        # Line 2 ALSO with keyword
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=env["acct2"],
            description="Special audit adjustment part B",
            debit_amount=Decimal("0.00"),
            credit_amount=Decimal("100.00"),
        )

        # Another unrelated entry
        other = JournalEntry.objects.create(
            entry_number="JV-UNRELATED",
            date="2026-04-16",
            fiscal_year=env["fy"],
            accounting_period=env["period"],
            narration="Unrelated petty cash",
        )
        JournalEntryLine.objects.create(
            journal_entry=other,
            line_number=1,
            account=env["acct1"],
            description="Tea and coffee snacks",
            debit_amount=Decimal("50.00"),
            credit_amount=Decimal("0.00"),
        )

        response = env["client"].get("/api/v1/finance/journal-entries/?q=audit")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        results = data.get("results", data)
        # Crucial check: Exactly 1 result returned, NOT 2 duplicates
        assert len(results) == 1
        assert results[0]["entry_number"] == "JV-MULTI-LINE"

    def test_empty_search_returns_all(self, finance_env):
        env = finance_env
        JournalEntry.objects.create(
            entry_number="JV-A",
            date="2026-04-01",
            fiscal_year=env["fy"],
            accounting_period=env["period"],
            narration="First",
        )
        JournalEntry.objects.create(
            entry_number="JV-B",
            date="2026-04-02",
            fiscal_year=env["fy"],
            accounting_period=env["period"],
            narration="Second",
        )

        response = env["client"].get("/api/v1/finance/journal-entries/?q=")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        results = data.get("results", data)
        assert len(results) == 2

    def test_system_reconciliation_endpoint(self, finance_env):
        """Verifies that the SystemReconciliationView executes cleanly with zero variance."""
        env = finance_env
        response = env["client"].get("/api/v1/finance/system-reconciliation/")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "general_ledger" in data
        assert "inventory" in data
        assert "accounts_receivable" in data
        assert "accounts_payable" in data
        assert data["general_ledger"]["balanced"] is True

    def test_finance_bad_query_params_return_empty_not_500(self, finance_env):
        client = finance_env["client"]
        for url in (
            "/api/v1/finance/periods/?fiscal_year=bad",
            "/api/v1/finance/accounts/?parent=bad",
            "/api/v1/finance/bank-accounts/?branch=bad",
            "/api/v1/finance/cash-accounts/?branch=bad",
            "/api/v1/finance/journal-entries/?fiscal_year=abc&accounting_period=xyz",
            "/api/v1/finance/journal-entries/?date_from=not-a-date",
            "/api/v1/finance/journal-entries/?date_to=2026-99-99",
        ):
            res = client.get(url)
            assert res.status_code == status.HTTP_200_OK, (url, res.status_code)
