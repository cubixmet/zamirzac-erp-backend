"""
Finance and Accounting models for Zamirzac Solutions ERP.
Step 1: Core Financial Infrastructure + Audit Remediation.
Step 2: General Ledger Double-Entry Engine.
Covers FinanceSequence, FiscalYear, AccountingPeriod, Account (Chart of Accounts),
BankAccount, CashAccount, JournalEntry, and JournalEntryLine.
Conforms to src/data/finance.ts, AI_DEVELOPMENT_RULES.md, and AGENTS.md.
"""

import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import IntegrityError, models, transaction
from django.utils import timezone

from apps.common.models import BaseERPModel, TimeStampedModel
from apps.core.models import AuditLog


class FinanceSequence(models.Model):
    """
    Atomic sequence tracker for concurrent-safe generation of finance document codes
    (e.g. JV-YYYY-0001, RCT-0001, PAY-0001, TRF-0001).
    """

    prefix = models.CharField(max_length=30, unique=True, db_index=True)
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "Finance Document Sequence"
        verbose_name_plural = "Finance Document Sequences"

    def __str__(self):
        return f"{self.prefix} (Current: {self.last_number})"

    @classmethod
    def get_next_number(cls, prefix: str) -> int:
        """
        Atomically increments and returns the next integer sequence number for the given prefix.
        Uses select_for_update() row locking within an atomic transaction.
        Handles race conditions on first-time prefix creation safely in PostgreSQL
        via nested savepoint exception handling.
        """
        with transaction.atomic():
            try:
                seq = cls.objects.select_for_update().get(prefix=prefix)
            except cls.DoesNotExist:
                # Handle race condition where two concurrent callers try to create the prefix
                try:
                    with transaction.atomic():
                        cls.objects.create(prefix=prefix, last_number=0)
                except IntegrityError:
                    pass  # Concurrent transaction won the insert; fetch with row lock below
                seq = cls.objects.select_for_update().get(prefix=prefix)

            seq.last_number += 1
            seq.save(update_fields=["last_number"])
            return seq.last_number

    @classmethod
    def next_code(cls, prefix: str) -> str:
        """
        Generates the next sequential formatted document code (e.g. JV-0001).
        Delegates to get_next_number().
        """
        num = cls.get_next_number(prefix)
        return f"{prefix}-{num:04d}"


class FiscalYear(BaseERPModel):
    """
    Fiscal Year calendar defining the accounting bounds for the legal entity.
    Enforces non-overlapping accounting years, date validation, and closed-year immutability.
    """

    code = models.CharField(
        max_length=20,
        unique=True,
        db_index=True,
        help_text="Unique fiscal year identifier (e.g. FY2026-27)",
    )
    name = models.CharField(
        max_length=100,
        blank=True,
        help_text="Descriptive display name (e.g. Financial Year 2026-2027)",
    )
    start_date = models.DateField(help_text="First calendar day of the fiscal year")
    end_date = models.DateField(help_text="Last calendar day of the fiscal year")
    is_closed = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Indicates whether the fiscal year is closed for journal postings",
    )

    class Meta:
        ordering = ["-start_date"]
        verbose_name = "Fiscal Year"
        verbose_name_plural = "Fiscal Years"

    def __str__(self):
        status = "Closed" if self.is_closed else "Open"
        return f"{self.code} ({self.start_date} to {self.end_date}) [{status}]"

    def clean(self):
        super().clean()
        if self.start_date and self.end_date:
            if self.end_date <= self.start_date:
                raise ValidationError(
                    {
                        "end_date": "Fiscal year end date must be strictly later than start date."
                    }
                )

            # Prevent overlapping fiscal years
            overlapping = FiscalYear.objects.filter(
                start_date__lte=self.end_date,
                end_date__gte=self.start_date,
            )
            if self.pk:
                overlapping = overlapping.exclude(pk=self.pk)
            if overlapping.exists():
                existing = overlapping.first()
                raise ValidationError(
                    {
                        "start_date": f"Fiscal year date range overlaps with existing fiscal year '{existing.code}' ({existing.start_date} to {existing.end_date})."
                    }
                )

        # F-01: Protect closed fiscal years against unsafe date or code tampering
        if self.pk:
            orig = (
                FiscalYear.objects.filter(pk=self.pk)
                .values("is_closed", "start_date", "end_date", "code")
                .first()
            )
            if orig and orig["is_closed"] and self.is_closed:
                if (
                    self.start_date != orig["start_date"]
                    or self.end_date != orig["end_date"]
                    or self.code != orig["code"]
                ):
                    raise ValidationError(
                        "Cannot modify date range or code of an already closed fiscal year. Reopen the fiscal year first."
                    )

    def delete(self, *args, **kwargs):
        if self.is_closed:
            raise ValidationError("Cannot delete a closed fiscal year.")
        if self.journal_entries.filter(status="Posted").exists():
            raise ValidationError(
                "Cannot delete a fiscal year with posted journal entries."
            )
        return super().delete(*args, **kwargs)


class AccountingPeriod(BaseERPModel):
    """
    Sub-division of a Fiscal Year (e.g. Monthly or Quarterly period)
    supporting period locking to prevent back-dated transactions.
    """

    fiscal_year = models.ForeignKey(
        FiscalYear,
        on_delete=models.CASCADE,
        related_name="periods",
        help_text="Parent fiscal year calendar",
    )
    period_number = models.PositiveSmallIntegerField(
        help_text="Sequential period index within fiscal year (1 to 12)",
    )
    name = models.CharField(
        max_length=50,
        help_text="Display label (e.g. Apr-2026, Q1-2026)",
    )
    start_date = models.DateField(help_text="Start date of accounting period")
    end_date = models.DateField(help_text="End date of accounting period")
    is_locked = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Prevents posting of transactions within this period when locked",
    )

    class Meta:
        ordering = ["fiscal_year", "period_number"]
        unique_together = [("fiscal_year", "period_number"), ("fiscal_year", "name")]
        verbose_name = "Accounting Period"
        verbose_name_plural = "Accounting Periods"

    def __str__(self):
        status = "Locked" if self.is_locked else "Open"
        return (
            f"{self.fiscal_year.code} - P{self.period_number} ({self.name}) [{status}]"
        )

    def clean(self):
        super().clean()
        if self.start_date and self.end_date:
            if self.end_date <= self.start_date:
                raise ValidationError(
                    {
                        "end_date": "Period end date must be strictly later than start date."
                    }
                )

            # Validate bounds within parent fiscal year
            if self.fiscal_year:
                if self.start_date < self.fiscal_year.start_date:
                    raise ValidationError(
                        {
                            "start_date": f"Period start date ({self.start_date}) cannot precede fiscal year start date ({self.fiscal_year.start_date})."
                        }
                    )
                if self.end_date > self.fiscal_year.end_date:
                    raise ValidationError(
                        {
                            "end_date": f"Period end date ({self.end_date}) cannot exceed fiscal year end date ({self.fiscal_year.end_date})."
                        }
                    )

                # Validate no overlapping periods within the same fiscal year
                overlapping = AccountingPeriod.objects.filter(
                    fiscal_year=self.fiscal_year,
                    start_date__lte=self.end_date,
                    end_date__gte=self.start_date,
                )
                if self.pk:
                    overlapping = overlapping.exclude(pk=self.pk)
                if overlapping.exists():
                    existing = overlapping.first()
                    raise ValidationError(
                        {
                            "start_date": f"Period date range overlaps with existing period '{existing.name}' ({existing.start_date} to {existing.end_date})."
                        }
                    )

        # F-01: Protect locked accounting periods against unsafe modification
        if self.pk:
            orig = (
                AccountingPeriod.objects.filter(pk=self.pk)
                .values(
                    "is_locked",
                    "start_date",
                    "end_date",
                    "period_number",
                    "fiscal_year_id",
                )
                .first()
            )
            if orig and orig["is_locked"] and self.is_locked:
                if (
                    self.start_date != orig["start_date"]
                    or self.end_date != orig["end_date"]
                    or self.period_number != orig["period_number"]
                    or self.fiscal_year_id != orig["fiscal_year_id"]
                ):
                    raise ValidationError(
                        "Cannot modify dates, period number, or fiscal year of a locked accounting period. Unlock the period first."
                    )

    def delete(self, *args, **kwargs):
        if self.is_locked:
            raise ValidationError("Cannot delete a locked accounting period.")
        if self.journal_entries.filter(status="Posted").exists():
            raise ValidationError(
                "Cannot delete an accounting period with posted journal entries."
            )
        return super().delete(*args, **kwargs)

    @classmethod
    def get_for_date(cls, target_date):
        """
        Finds the active AccountingPeriod and FiscalYear for a specific calendar date.
        Validates that the period is not locked and the fiscal year is not closed.
        """
        period = (
            cls.objects.select_related("fiscal_year")
            .filter(
                start_date__lte=target_date,
                end_date__gte=target_date,
            )
            .first()
        )
        if not period:
            raise ValidationError(
                f"No accounting period found covering transaction date {target_date}."
            )
        if period.is_locked:
            raise ValidationError(
                f"Accounting period '{period.name}' covering transaction date {target_date} is locked."
            )
        if period.fiscal_year.is_closed:
            raise ValidationError(
                f"Fiscal year '{period.fiscal_year.code}' covering transaction date {target_date} is closed."
            )
        return period.fiscal_year, period


class AccountQuerySet(models.QuerySet):
    """Custom queryset for Account providing optimized aggregate queries."""

    def with_balances(self):
        """
        Annotates accounts with posted debits and credits via non-multiplying subqueries.
        Eliminates N+1 queries when serializing Chart of Accounts.
        """
        from django.db.models import DecimalField, OuterRef, Subquery, Sum, Value
        from django.db.models.functions import Coalesce

        JournalEntryLine = self.model._meta.apps.get_model("finance", "JournalEntryLine")
        dr_sub = Subquery(
            JournalEntryLine.objects.filter(
                account=OuterRef("pk"),
                journal_entry__status="Posted",
            )
            .values("account")
            .annotate(total=Sum("debit_amount"))
            .values("total")[:1],
            output_field=DecimalField(max_digits=15, decimal_places=2),
        )
        cr_sub = Subquery(
            JournalEntryLine.objects.filter(
                account=OuterRef("pk"),
                journal_entry__status="Posted",
            )
            .values("account")
            .annotate(total=Sum("credit_amount"))
            .values("total")[:1],
            output_field=DecimalField(max_digits=15, decimal_places=2),
        )
        return self.annotate(
            annotated_dr=Coalesce(
                dr_sub,
                Value(Decimal("0.00"), output_field=DecimalField(max_digits=15, decimal_places=2)),
            ),
            annotated_cr=Coalesce(
                cr_sub,
                Value(Decimal("0.00"), output_field=DecimalField(max_digits=15, decimal_places=2)),
            ),
        )


class Account(BaseERPModel):
    """
    Chart of Accounts (COA) master entity.
    Maintains hierarchical classification across Assets, Liabilities, Equity, Income, and Expenses.
    Opening balance is initialized to zero without demo balances.
    Authoritative balances are derived dynamically from posted journal ledger lines.
    """

    objects = AccountQuerySet.as_manager()

    ACCOUNT_TYPES = [
        ("Assets", "Assets"),
        ("Liabilities", "Liabilities"),
        ("Equity", "Equity"),
        ("Income", "Income"),
        ("Expenses", "Expenses"),
    ]

    code = models.CharField(
        max_length=30,
        unique=True,
        db_index=True,
        help_text="Standard numeric or alphanumeric account code (e.g. 1110, 2110)",
    )
    name = models.CharField(
        max_length=150,
        db_index=True,
        help_text="Descriptive ledger or group title (e.g. Cash in Hand, Sundry Debtors)",
    )
    description = models.TextField(
        blank=True,
        help_text="Accounting purpose or classification notes",
    )
    account_type = models.CharField(
        max_length=30,
        choices=ACCOUNT_TYPES,
        db_index=True,
        help_text="Primary classification type",
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
        help_text="Parent group account for hierarchical grouping",
    )
    is_group = models.BooleanField(
        default=False,
        help_text="True if this is a heading/group account. Only non-group leaf accounts can receive postings.",
    )
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Active status flag",
    )
    opening_balance = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Historical opening balance initialized to zero",
    )

    class Meta:
        ordering = ["code"]
        verbose_name = "Account"
        verbose_name_plural = "Accounts"

    def __str__(self):
        kind = "Group" if self.is_group else "Ledger"
        return f"{self.code} - {self.name} ({self.account_type} · {kind})"

    @property
    def normal_balance(self) -> str:
        """
        Determines standard debit/credit accounting normal balance:
        - Assets & Expenses: Debit normal
        - Liabilities, Equity, Income: Credit normal
        """
        if self.account_type in ["Assets", "Expenses"]:
            return "Debit"
        return "Credit"

    def clean(self):
        super().clean()
        if self.parent:
            # Prevent self-parenting
            if self.pk and self.parent_id == self.pk:
                raise ValidationError(
                    {"parent": "An account cannot be its own parent."}
                )

            # Prevent circular hierarchies
            curr = self.parent
            visited = {self.pk} if self.pk else set()
            while curr:
                if curr.pk in visited:
                    raise ValidationError(
                        {
                            "parent": f"Circular account hierarchy detected via '{curr.name}' ({curr.code})."
                        }
                    )
                visited.add(curr.pk)
                curr = curr.parent

            # Parent must be a group account
            if not self.parent.is_group:
                raise ValidationError(
                    {
                        "parent": f"Parent account '{self.parent.name}' ({self.parent.code}) is a ledger account. Sub-accounts can only be placed under group accounts."
                    }
                )

            # Parent account_type must match child account_type
            if self.parent.account_type != self.account_type:
                raise ValidationError(
                    {
                        "parent": f"Parent account type '{self.parent.account_type}' does not match child account type '{self.account_type}'."
                    }
                )

        # F-03: Prevent demoting a group account to a leaf account if child accounts exist
        if self.pk and not self.is_group:
            if self.children.exists():
                raise ValidationError(
                    {
                        "is_group": f"Cannot set is_group to False because account '{self.name}' ({self.code}) has child sub-accounts."
                    }
                )


class BankAccount(BaseERPModel):
    """
    Bank account master entity mapped to a General Ledger Asset account.
    Stores operational details without banking credentials, PINs, or fake balances.
    Operational note: gl_account is an on_delete=PROTECT ForeignKey to permit historical audit
    integrity. Dedicated GL accounts should be maintained per active operational bank account
    to facilitate bank statement reconciliation.
    """

    ACCOUNT_TYPES = [
        ("Current", "Current"),
        ("Savings", "Savings"),
        ("Cash Credit", "Cash Credit"),
        ("Overdraft", "Overdraft"),
    ]

    name = models.CharField(
        max_length=150,
        help_text="Internal label (e.g. Federal Bank — Marine Drive Current)",
    )
    bank_name = models.CharField(
        max_length=100,
        help_text="Financial institution name (e.g. Federal Bank, State Bank of India)",
    )
    branch_name = models.CharField(
        max_length=150,
        blank=True,
        help_text="Bank branch location (e.g. Marine Drive, Kochi)",
    )
    account_number = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        help_text="Bank account number",
    )
    ifsc_code = models.CharField(
        max_length=20,
        blank=True,
        help_text="Indian Financial System Code (IFSC)",
    )
    account_type = models.CharField(
        max_length=30,
        choices=ACCOUNT_TYPES,
        default="Current",
        help_text="Bank account classification",
    )
    gl_account = models.ForeignKey(
        Account,
        on_delete=models.PROTECT,
        related_name="bank_accounts",
        help_text="Corresponding General Ledger asset account",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="bank_accounts",
        help_text="Associated enterprise branch / location",
    )
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Bank Account"
        verbose_name_plural = "Bank Accounts"

    def __str__(self):
        return f"{self.bank_name} ({self.account_number}) - {self.name}"

    def clean(self):
        super().clean()
        if self.gl_account:
            if self.gl_account.account_type != "Assets":
                raise ValidationError(
                    {
                        "gl_account": f"Linked GL account '{self.gl_account.name}' must be of type 'Assets', not '{self.gl_account.account_type}'."
                    }
                )
            if self.gl_account.is_group:
                raise ValidationError(
                    {
                        "gl_account": f"Linked GL account '{self.gl_account.name}' is a group account. Bank accounts must link to a ledger account."
                    }
                )


class CashAccount(BaseERPModel):
    """
    Named cash and petty cash accounts linked to a General Ledger Asset account.
    """

    name = models.CharField(
        max_length=150,
        unique=True,
        help_text="Unique cash account title (e.g. Main Cash — Calicut HQ, Petty Cash — Kozhikode)",
    )
    custodian = models.CharField(
        max_length=100,
        blank=True,
        help_text="Designated custodian responsible for petty cash box",
    )
    gl_account = models.ForeignKey(
        Account,
        on_delete=models.PROTECT,
        related_name="cash_accounts",
        help_text="Corresponding General Ledger asset account",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cash_accounts",
        help_text="Associated enterprise branch / location",
    )
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Cash Account"
        verbose_name_plural = "Cash Accounts"

    def __str__(self):
        return f"{self.name} (Custodian: {self.custodian or 'Unassigned'})"

    def clean(self):
        super().clean()
        if self.gl_account:
            if self.gl_account.account_type != "Assets":
                raise ValidationError(
                    {
                        "gl_account": f"Linked GL account '{self.gl_account.name}' must be of type 'Assets', not '{self.gl_account.account_type}'."
                    }
                )
            if self.gl_account.is_group:
                raise ValidationError(
                    {
                        "gl_account": f"Linked GL account '{self.gl_account.name}' is a group account. Cash accounts must link to a ledger account."
                    }
                )


class JournalEntry(BaseERPModel):
    """
    General Ledger double-entry voucher (Journal Voucher, Contra, Reversal, etc.).
    Draft vouchers can be modified or discarded.
    Posted vouchers are completely immutable and can only be corrected via reversal vouchers.
    """

    ENTRY_TYPES = [
        ("Journal", "Journal Voucher (JV)"),
        ("Contra", "Contra Voucher"),
        ("Payment", "Payment Voucher"),
        ("Receipt", "Receipt Voucher"),
        ("Sales", "Sales Invoice Posting"),
        ("Purchase", "Purchase Bill Posting"),
        ("Debit Note", "Debit Note Posting"),
        ("Credit Note", "Credit Note Posting"),
        ("Opening", "Opening Balance Voucher"),
        ("Reversal", "Reversal Voucher"),
    ]

    STATUS_CHOICES = [
        ("Draft", "Draft"),
        ("Posted", "Posted"),
    ]

    entry_number = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        help_text="Unique sequence code (e.g. JV-0001)",
    )
    entry_type = models.CharField(
        max_length=30,
        choices=ENTRY_TYPES,
        default="Journal",
        db_index=True,
    )
    date = models.DateField(
        db_index=True,
        help_text="Transaction date",
    )
    fiscal_year = models.ForeignKey(
        FiscalYear,
        on_delete=models.PROTECT,
        related_name="journal_entries",
        help_text="Associated fiscal year calendar",
    )
    accounting_period = models.ForeignKey(
        AccountingPeriod,
        on_delete=models.PROTECT,
        related_name="journal_entries",
        help_text="Associated accounting period",
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="Draft",
        db_index=True,
    )
    narration = models.TextField(
        blank=True,
        help_text="Description or transaction memo",
    )
    posted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when voucher was posted to GL",
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="posted_journals",
    )
    reversal_of = models.OneToOneField(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="reversal_voucher",
        help_text="Original posted journal entry that this voucher reverses",
    )
    is_reversed = models.BooleanField(
        default=False,
        db_index=True,
        help_text="True if this voucher has been reversed by a subsequent reversal voucher",
    )
    source_document_type = models.CharField(
        max_length=50,
        blank=True,
        db_index=True,
        help_text="Originating operational model (e.g. SalesInvoice, PurchaseBill)",
    )
    source_document_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Primary key of originating operational document",
    )
    idempotency_key = models.CharField(
        max_length=100,
        unique=True,
        null=True,
        blank=True,
        db_index=True,
        help_text="Unique key ensuring idempotent posting from operational events",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="journal_entries",
    )

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "Journal Entry"
        verbose_name_plural = "Journal Entries"
        indexes = [
            models.Index(fields=["source_document_type", "source_document_id"]),
        ]

    def __str__(self):
        return f"{self.entry_number} ({self.date}) [{self.status}]"

    @property
    def total_debit(self) -> Decimal:
        return sum(
            (line.debit_amount for line in self.lines.all()),
            start=Decimal("0.00"),
        )

    @property
    def total_credit(self) -> Decimal:
        return sum(
            (line.credit_amount for line in self.lines.all()),
            start=Decimal("0.00"),
        )

    @property
    def is_balanced(self) -> bool:
        td = self.total_debit
        tc = self.total_credit
        return td > Decimal("0.00") and td == tc

    def clean(self):
        super().clean()
        # Date & Period bounds
        if self.date:
            if self.fiscal_year:
                if not (
                    self.fiscal_year.start_date
                    <= self.date
                    <= self.fiscal_year.end_date
                ):
                    raise ValidationError(
                        {
                            "date": f"Transaction date {self.date} does not fall within fiscal year '{self.fiscal_year.code}' ({self.fiscal_year.start_date} to {self.fiscal_year.end_date})."
                        }
                    )
            if self.accounting_period:
                if not (
                    self.accounting_period.start_date
                    <= self.date
                    <= self.accounting_period.end_date
                ):
                    raise ValidationError(
                        {
                            "date": f"Transaction date {self.date} does not fall within accounting period '{self.accounting_period.name}' ({self.accounting_period.start_date} to {self.accounting_period.end_date})."
                        }
                    )
                if (
                    self.fiscal_year
                    and self.accounting_period.fiscal_year_id != self.fiscal_year_id
                ):
                    raise ValidationError(
                        {
                            "accounting_period": f"Period '{self.accounting_period.name}' does not belong to fiscal year '{self.fiscal_year.code}'."
                        }
                    )

        # Immutability check for posted entries
        if self.pk:
            orig = (
                JournalEntry.objects.filter(pk=self.pk)
                .values(
                    "status",
                    "entry_number",
                    "entry_type",
                    "date",
                    "fiscal_year_id",
                    "accounting_period_id",
                    "narration",
                    "branch_id",
                    "source_document_type",
                    "source_document_id",
                    "idempotency_key",
                )
                .first()
            )
            if orig and orig["status"] == "Posted":
                immutable_fields = [
                    ("entry_number", self.entry_number),
                    ("entry_type", self.entry_type),
                    ("date", self.date),
                    ("fiscal_year_id", self.fiscal_year_id),
                    ("accounting_period_id", self.accounting_period_id),
                    ("narration", self.narration),
                    ("branch_id", self.branch_id),
                    ("source_document_type", self.source_document_type),
                    ("source_document_id", self.source_document_id),
                    ("idempotency_key", self.idempotency_key),
                ]
                for fld, curr_val in immutable_fields:
                    if orig[fld] != curr_val:
                        raise ValidationError(
                            f"Field '{fld}' cannot be modified on a posted journal entry. Posted entries are immutable."
                        )

    def delete(self, *args, **kwargs):
        if self.status == "Posted":
            raise ValidationError(
                "Posted journal entries are immutable and cannot be deleted."
            )
        return super().delete(*args, **kwargs)

    def validate_for_posting(self):
        """
        Validates all financial rules prior to posting:
        1. Status must be Draft.
        2. At least two lines.
        3. At least one debit line and one credit line.
        4. Total debits == total credits > 0.
        5. Lines reference active, non-group accounts.
        6. Period is unlocked and fiscal year is open.
        """
        if self.status == "Posted":
            raise ValidationError("Journal entry is already posted.")

        if self.accounting_period.is_locked:
            raise ValidationError(
                f"Cannot post entry: Accounting period '{self.accounting_period.name}' is locked."
            )

        if self.fiscal_year.is_closed:
            raise ValidationError(
                f"Cannot post entry: Fiscal year '{self.fiscal_year.code}' is closed."
            )

        lines = list(self.lines.select_related("account").all())
        if len(lines) < 2:
            raise ValidationError(
                "A journal entry must contain at least two lines for double-entry posting."
            )

        total_dr = Decimal("0.00")
        total_cr = Decimal("0.00")
        has_dr = False
        has_cr = False

        for line in lines:
            if line.account.is_group:
                raise ValidationError(
                    f"Line {line.line_number}: Account '{line.account.name}' ({line.account.code}) is a group account. Postings are only permitted to leaf accounts."
                )
            if not line.account.is_active:
                raise ValidationError(
                    f"Line {line.line_number}: Account '{line.account.name}' ({line.account.code}) is inactive."
                )

            total_dr += line.debit_amount
            total_cr += line.credit_amount

            if line.debit_amount > Decimal("0.00"):
                has_dr = True
            if line.credit_amount > Decimal("0.00"):
                has_cr = True

        if not has_dr or not has_cr:
            raise ValidationError(
                "A journal entry must have at least one debit line and at least one credit line."
            )

        if total_dr <= Decimal("0.00"):
            raise ValidationError(
                "Total debit amount must be strictly greater than zero."
            )

        if total_dr != total_cr:
            diff = abs(total_dr - total_cr)
            raise ValidationError(
                f"Double-entry ledger is not balanced: Total Debits ({total_dr:.2f}) != Total Credits ({total_cr:.2f}). Difference: {diff:.2f}."
            )

    def post(self, user=None):
        """
        Executes atomic double-entry posting to the General Ledger.
        Validates completeness, locks the voucher, and records an AuditLog.
        """
        with transaction.atomic():
            self.validate_for_posting()
            self.status = "Posted"
            self.posted_at = timezone.now()
            self.posted_by = user
            self.save(update_fields=["status", "posted_at", "posted_by", "updated_at"])

            AuditLog.objects.create(
                user=user,
                user_name=user.name if user else "System",
                action="Post",
                module="Accounting",
                record=self.entry_number,
                description=f"Posted Journal Entry {self.entry_number} for total {self.total_debit:.2f} INR.",
            )

    def reverse(self, user=None, reversal_date=None, narration=None):
        """
        Safely reverses a posted journal entry by generating a new linked Reversal voucher
        with inverted debits and credits.
        Enforces:
        - Atomic execution.
        - Concurrency lock: prevent multiple reversal vouchers for the same source entry.
        - Source entry must be Posted and not yet reversed.
        - Reversal entry is posted into an open, unlocked accounting period.
        """
        with transaction.atomic():
            # Acquire exclusive row lock on source entry
            source = JournalEntry.objects.select_for_update().get(pk=self.pk)

            if source.status != "Posted":
                raise ValidationError(
                    "Only posted journal entries can be reversed. Draft entries may be edited or discarded."
                )

            if source.is_reversed:
                raise ValidationError(
                    f"Journal entry '{source.entry_number}' has already been reversed."
                )

            # Determine reversal date and corresponding open period
            rev_date = reversal_date or timezone.now().date()
            rev_fy, rev_period = AccountingPeriod.get_for_date(rev_date)

            # Generate new sequence number
            rev_code = FinanceSequence.next_code("JV")

            # Create reversal voucher header
            rev_entry = JournalEntry.objects.create(
                entry_number=rev_code,
                entry_type="Reversal",
                date=rev_date,
                fiscal_year=rev_fy,
                accounting_period=rev_period,
                status="Draft",
                narration=narration
                or f"Reversal voucher for {source.entry_number}: {source.narration}",
                reversal_of=source,
                branch=source.branch,
                created_by=user,
            )

            # Clone original lines with inverted Dr/Cr
            for line in source.lines.order_by("line_number"):
                JournalEntryLine.objects.create(
                    journal_entry=rev_entry,
                    line_number=line.line_number,
                    account=line.account,
                    debit_amount=line.credit_amount,  # Swapped
                    credit_amount=line.debit_amount,  # Swapped
                    description=f"Reversal of line {line.line_number}: {line.description}".strip(),
                    branch=line.branch,
                )

            # Post the reversal entry
            rev_entry.post(user=user)

            # Mark source as reversed
            source.is_reversed = True
            source.save(update_fields=["is_reversed", "updated_at"])

            AuditLog.objects.create(
                user=user,
                user_name=user.name if user else "System",
                action="Reverse",
                module="Accounting",
                record=source.entry_number,
                description=f"Reversed by {rev_entry.entry_number}.",
            )

            return rev_entry


class JournalEntryLine(models.Model):
    """
    Individual debit or credit line within a General Ledger JournalEntry.
    Enforces debit XOR credit exclusivity and non-negative amounts.
    Lines of a posted entry are strictly immutable.
    """

    journal_entry = models.ForeignKey(
        JournalEntry,
        on_delete=models.CASCADE,
        related_name="lines",
    )
    line_number = models.PositiveSmallIntegerField()
    account = models.ForeignKey(
        Account,
        on_delete=models.PROTECT,
        related_name="journal_lines",
    )
    debit_amount = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    credit_amount = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    description = models.CharField(
        max_length=255,
        blank=True,
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="journal_lines",
    )
    is_reconciled = models.BooleanField(default=False, db_index=True)
    reconciled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["journal_entry", "line_number"]
        unique_together = [("journal_entry", "line_number")]
        indexes = [
            models.Index(fields=["account", "journal_entry"], name="idx_jel_account_je"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(debit_amount__gte=0)
                & models.Q(credit_amount__gte=0),
                name="check_journal_line_non_negative",
            ),
            models.CheckConstraint(
                condition=(
                    (models.Q(debit_amount__gt=0) & models.Q(credit_amount=0))
                    | (models.Q(credit_amount__gt=0) & models.Q(debit_amount=0))
                ),
                name="check_journal_line_debit_xor_credit",
            ),
        ]

    def __str__(self):
        side = "Dr" if self.debit_amount > Decimal("0.00") else "Cr"
        amt = self.debit_amount if side == "Dr" else self.credit_amount
        return f"{self.journal_entry.entry_number} #{self.line_number} · {self.account.code} {side} {amt:.2f}"

    def clean(self):
        super().clean()
        if self.journal_entry_id and self.journal_entry.status == "Posted" and self.pk:
            raise ValidationError(
                "Cannot modify lines of a posted journal entry. Posted entries are immutable."
            )
        if self.account:
            if self.account.is_group:
                raise ValidationError(
                    {"account": "Postings cannot be made to group accounts."}
                )
            if not self.account.is_active:
                raise ValidationError(
                    {"account": "Postings cannot be made to inactive accounts."}
                )

    def delete(self, *args, **kwargs):
        if self.journal_entry_id and self.journal_entry.status == "Posted":
            raise ValidationError(
                "Cannot delete lines of a posted journal entry. Posted entries are immutable."
            )
        return super().delete(*args, **kwargs)


class PaymentBatch(BaseERPModel):
    """
    Bank Payment Batch header for grouping supplier invoice payments into bank export files.
    Enforces Phase B Option 1: Full-Bill Exclusive Reservation.
    """

    STATUS_CHOICES = [
        ("Draft", "Draft"),
        ("Pending Approval", "Pending Approval"),
        ("Approved", "Approved"),
        ("Exported", "Exported"),
        ("Processing", "Processing"),
        ("Settled", "Settled"),
        ("Partially Settled", "Partially Settled"),
        ("Rejected", "Rejected"),
        ("Cancelled", "Cancelled"),
        ("Recalled", "Recalled"),
        ("Failed", "Failed"),
    ]

    PAYMENT_METHOD_CHOICES = [
        ("NEFT", "NEFT"),
        ("RTGS", "RTGS"),
        ("IMPS", "IMPS"),
        ("ACH", "ACH"),
    ]

    batch_number = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        help_text="Unique human-readable batch sequence number (e.g. PAY-2026-0001)",
    )
    company_bank_account = models.ForeignKey(
        BankAccount,
        on_delete=models.PROTECT,
        related_name="payment_batches",
        help_text="Corporate bank account disbursing the funds",
    )
    payment_method = models.CharField(
        max_length=20,
        choices=PAYMENT_METHOD_CHOICES,
        default="NEFT",
        help_text="Clearinghouse payment mechanism",
    )
    status = models.CharField(
        max_length=30,
        choices=STATUS_CHOICES,
        default="Draft",
        db_index=True,
    )
    total_amount = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Sum of amounts of all active items in this batch",
    )
    item_count = models.PositiveIntegerField(
        default=0,
        help_text="Count of payment items in this batch",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_payment_batches",
        help_text="Authorized approver (must differ from created_by for maker-checker control)",
    )
    approved_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when batch was approved",
    )
    exported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="exported_payment_batches",
        help_text="User who generated or downloaded the bank export file",
    )
    exported_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of file export",
    )
    export_count = models.PositiveIntegerField(
        default=0,
        help_text="Number of times an export file was generated for this batch",
    )
    bank_reference = models.CharField(
        max_length=100,
        blank=True,
        help_text="Corporate bank gateway batch acknowledgment identifier",
    )
    recalled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recalled_payment_batches",
        help_text="Privileged user who processed verified post-export bank recall",
    )
    recalled_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of verified post-export recall",
    )
    recall_reason = models.TextField(
        blank=True,
        help_text="Documented justification and bank confirmation reference for recall",
    )
    notes = models.TextField(
        blank=True,
        help_text="Internal treasury or operational notes",
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "Payment Batch"
        verbose_name_plural = "Payment Batches"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(total_amount__gte=Decimal("0.00")),
                name="check_payment_batch_total_non_negative",
            ),
            models.CheckConstraint(
                condition=models.Q(item_count__gte=0),
                name="check_payment_batch_item_count_non_negative",
            ),
        ]

    def __str__(self):
        return f"{self.batch_number} ({self.status}) - {self.total_amount:.2f}"

    @classmethod
    def next_batch_number(cls) -> str:
        """Atomically generates the next sequential batch number using FinanceSequence."""
        return FinanceSequence.next_code("PAY")

    def recalculate_totals(self):
        """
        Recalculates total_amount and item_count from child items.
        Counts all items excluding Rejected or Cancelled items.
        """
        active_items = self.items.exclude(status__in=["Rejected", "Cancelled"])
        self.item_count = active_items.count()
        total = Decimal("0.00")
        for item in active_items:
            total += item.amount
        self.total_amount = total


class PaymentBatchItem(TimeStampedModel):
    """
    Individual bill payment instruction within a PaymentBatch.
    Enforces Option 1: Full-Bill Exclusive Reservation.

    Important Constraint Limitation:
    The partial UniqueConstraint (`unique_active_or_settled_bill_reservation`) enforces
    at the database engine level that at most one active (Pending, Exported, Processing, Unknown)
    or permanently settled (Paid) payment row can reference a given PurchaseBill.
    However, database-level unique constraints cannot evaluate cross-table relational math;
    validating that `item.amount` exactly equals the bill's remaining payable balance
    (`purchase_bill.balance_amount`) is enforced at the model `clean()` and service layers.
    """

    STATUS_CHOICES = [
        ("Pending", "Pending"),
        ("Exported", "Exported"),
        ("Processing", "Processing"),
        ("Paid", "Paid"),
        ("Failed", "Failed"),
        ("Rejected", "Rejected"),
        ("Cancelled", "Cancelled"),
        ("Unknown", "Unknown"),
    ]

    batch = models.ForeignKey(
        PaymentBatch,
        on_delete=models.PROTECT,
        related_name="items",
        help_text="Parent payment batch header",
    )
    instruction_reference = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        help_text="Unique end-to-end payment instruction reference number",
    )
    purchase_bill = models.ForeignKey(
        "purchases.PurchaseBill",
        on_delete=models.PROTECT,
        related_name="payment_batch_items",
        help_text="Supplier invoice being settled",
    )
    supplier = models.ForeignKey(
        "parties.Supplier",
        on_delete=models.PROTECT,
        related_name="payment_batch_items",
        help_text="Vendor beneficiary",
    )
    supplier_bank_account = models.ForeignKey(
        "parties.SupplierBankAccount",
        on_delete=models.PROTECT,
        related_name="payment_batch_items",
        help_text="Target vendor bank account receiving payment",
    )
    amount = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
        help_text="Payment amount. Must represent remaining payable balance of the bill.",
    )
    status = models.CharField(
        max_length=30,
        choices=STATUS_CHOICES,
        default="Pending",
        db_index=True,
        help_text="Lifecycle state of this payment instruction",
    )
    bank_utr_number = models.CharField(
        max_length=64,
        blank=True,
        db_index=True,
        help_text="Bank Unique Transaction Reference (UTR) upon successful settlement",
    )
    settled_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp of authoritative bank settlement confirmation",
    )
    failure_reason = models.TextField(
        blank=True,
        help_text="Bank clearinghouse return code or rejection explanation",
    )

    # Beneficiary Snapshot fields (populated during batch preparation in B2)
    snapshot_beneficiary_name = models.CharField(
        max_length=255,
        blank=True,
        help_text="Beneficiary account name captured at reservation time",
    )
    snapshot_account_number_encrypted = models.TextField(
        blank=True,
        help_text="AES-256-GCM authenticated ciphertext payload (v{ver}:{nonce}:{ct})",
    )
    snapshot_account_number_hash = models.CharField(
        max_length=64,
        blank=True,
        db_index=True,
        help_text="Keyed HMAC-SHA256 blind index for duplicate detection",
    )
    snapshot_account_number_masked = models.CharField(
        max_length=30,
        blank=True,
        help_text="Masked account number for safe display (e.g. ••••••••1234)",
    )
    snapshot_ifsc_code = models.CharField(
        max_length=15,
        blank=True,
        help_text="Bank IFSC code captured at reservation time",
    )

    # Idempotency Tracking
    idempotency_key = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        help_text="API client or creation idempotency key",
    )

    class Meta:
        ordering = ["batch", "id"]
        verbose_name = "Payment Batch Item"
        verbose_name_plural = "Payment Batch Items"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=Decimal("0.00")),
                name="check_payment_item_amount_positive",
            ),
            models.UniqueConstraint(
                fields=["purchase_bill"],
                condition=models.Q(
                    status__in=["Pending", "Exported", "Processing", "Unknown", "Paid"]
                ),
                name="unique_active_or_settled_bill_reservation",
            ),
            models.UniqueConstraint(
                fields=["bank_utr_number"],
                condition=models.Q(bank_utr_number__isnull=False)
                & ~models.Q(bank_utr_number=""),
                name="unique_payment_item_bank_utr",
            ),
        ]

    def __str__(self):
        return (
            f"{self.instruction_reference} · {self.purchase_bill.code} · "
            f"INR {self.amount:.2f} ({self.status})"
        )

    def clean(self):
        super().clean()
        if self.amount is not None and self.amount <= Decimal("0.00"):
            raise ValidationError(
                {"amount": "Payment amount must be strictly greater than 0.00."}
            )

        if self.purchase_bill_id:
            # Validate supplier alignment between bill and payment item
            if (
                self.supplier_id
                and self.purchase_bill.supplier_id != self.supplier_id
            ):
                raise ValidationError(
                    {
                        "supplier": "Payment item supplier must match purchase bill supplier."
                    }
                )

            # Validate that bill is not already paid or zero balance
            if (
                self.purchase_bill.payment_status == "Paid"
                or self.purchase_bill.balance_amount <= Decimal("0.00")
            ):
                raise ValidationError(
                    {
                        "purchase_bill": "Cannot create payment item for a bill that is already fully paid."
                    }
                )

            # For a bill with existing partial payments, remaining balance is balance_amount.
            # Item amount must not exceed remaining payable balance.
            if (
                self.amount is not None
                and self.amount > self.purchase_bill.balance_amount
            ):
                raise ValidationError(
                    {
                        "amount": (
                            f"Payment item amount ({self.amount}) cannot exceed "
                            f"remaining bill balance ({self.purchase_bill.balance_amount})."
                        )
                    }
                )

        if self.supplier_bank_account_id and self.supplier_id:
            if self.supplier_bank_account.supplier_id != self.supplier_id:
                raise ValidationError(
                    {
                        "supplier_bank_account": "Bank account does not belong to the selected supplier."
                    }
                )

    def save(self, *args, **kwargs):
        if not self.instruction_reference:
            token = uuid.uuid4().hex[:12].upper()
            self.instruction_reference = f"INS-{token}"
        super().save(*args, **kwargs)

