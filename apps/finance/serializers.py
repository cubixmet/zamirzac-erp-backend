"""
Serializers for Finance application.
Step 1: Core Financial Infrastructure + Audit Remediation.
Step 2: General Ledger Double-Entry Engine.
"""

from decimal import Decimal

from rest_framework import serializers

from apps.finance.models import (
    Account,
    AccountingPeriod,
    BankAccount,
    CashAccount,
    FiscalYear,
    FinanceSequence,
    JournalEntry,
    JournalEntryLine,
    PaymentBatch,
    PaymentBatchItem,
)
from apps.parties.serializers import (
    MaskedAccountNumberField,
    reject_masked_account_number,
)


class FiscalYearSerializer(serializers.ModelSerializer):
    """Serializes Fiscal Year accounting calendars with strict date overlap validation."""

    class Meta:
        model = FiscalYear
        fields = [
            "id",
            "uuid",
            "code",
            "name",
            "start_date",
            "end_date",
            "is_closed",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]

    def validate(self, attrs):
        instance = getattr(self, "instance", None)
        start = attrs.get("start_date", instance.start_date if instance else None)
        end = attrs.get("end_date", instance.end_date if instance else None)

        if instance and instance.is_closed:
            # F-01: Disallow tampering with dates or code on closed fiscal year
            if (
                attrs.get("start_date", instance.start_date) != instance.start_date
                or attrs.get("end_date", instance.end_date) != instance.end_date
                or attrs.get("code", instance.code) != instance.code
            ):
                raise serializers.ValidationError(
                    "Cannot modify dates or code of an already closed fiscal year. Reopen the fiscal year first."
                )

        if start and end:
            if end <= start:
                raise serializers.ValidationError(
                    {
                        "end_date": "Fiscal year end date must be strictly later than start date."
                    }
                )

            overlapping = FiscalYear.objects.filter(
                start_date__lte=end,
                end_date__gte=start,
            )
            if instance:
                overlapping = overlapping.exclude(pk=instance.pk)
            if overlapping.exists():
                existing = overlapping.first()
                raise serializers.ValidationError(
                    {
                        "start_date": f"Fiscal year date range overlaps with existing fiscal year '{existing.code}' ({existing.start_date} to {existing.end_date})."
                    }
                )

        return attrs


class AccountingPeriodSerializer(serializers.ModelSerializer):
    """Serializes accounting periods within a fiscal year."""

    fiscal_year_code = serializers.CharField(source="fiscal_year.code", read_only=True)

    class Meta:
        model = AccountingPeriod
        fields = [
            "id",
            "uuid",
            "fiscal_year",
            "fiscal_year_code",
            "period_number",
            "name",
            "start_date",
            "end_date",
            "is_locked",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "fiscal_year_code",
            "created_at",
            "updated_at",
        ]

    def validate(self, attrs):
        instance = getattr(self, "instance", None)
        fy = attrs.get("fiscal_year", instance.fiscal_year if instance else None)
        start = attrs.get("start_date", instance.start_date if instance else None)
        end = attrs.get("end_date", instance.end_date if instance else None)

        if instance and instance.is_locked:
            # F-01: Disallow tampering with dates or period number on locked period
            if (
                attrs.get("start_date", instance.start_date) != instance.start_date
                or attrs.get("end_date", instance.end_date) != instance.end_date
                or attrs.get("period_number", instance.period_number)
                != instance.period_number
                or (fy and fy.pk != instance.fiscal_year_id)
            ):
                raise serializers.ValidationError(
                    "Cannot modify dates, period number, or fiscal year of a locked accounting period. Unlock the period first."
                )

        if start and end:
            if end <= start:
                raise serializers.ValidationError(
                    {
                        "end_date": "Period end date must be strictly later than start date."
                    }
                )

            if fy:
                if start < fy.start_date:
                    raise serializers.ValidationError(
                        {
                            "start_date": f"Period start date ({start}) cannot precede fiscal year start date ({fy.start_date})."
                        }
                    )
                if end > fy.end_date:
                    raise serializers.ValidationError(
                        {
                            "end_date": f"Period end date ({end}) cannot exceed fiscal year end date ({fy.end_date})."
                        }
                    )

                overlapping = AccountingPeriod.objects.filter(
                    fiscal_year=fy,
                    start_date__lte=end,
                    end_date__gte=start,
                )
                if instance:
                    overlapping = overlapping.exclude(pk=instance.pk)
                if overlapping.exists():
                    existing = overlapping.first()
                    raise serializers.ValidationError(
                        {
                            "start_date": f"Period date range overlaps with existing period '{existing.name}' ({existing.start_date} to {existing.end_date})."
                        }
                    )

        return attrs


class AccountSerializer(serializers.ModelSerializer):
    """
    Serializes Chart of Accounts (COA) entities.
    Enforces tree hierarchy rules: no self-parenting, no circular loops,
    matching parent types, group-only parents, and protection against demoting group accounts with children.
    """

    parent_code = serializers.CharField(source="parent.code", read_only=True)
    parent_name = serializers.CharField(source="parent.name", read_only=True)
    normal_balance = serializers.CharField(read_only=True)
    current_balance = serializers.SerializerMethodField()

    class Meta:
        model = Account
        fields = [
            "id",
            "uuid",
            "code",
            "name",
            "description",
            "account_type",
            "parent",
            "parent_code",
            "parent_name",
            "is_group",
            "is_active",
            "opening_balance",
            "normal_balance",
            "current_balance",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "parent_code",
            "parent_name",
            "normal_balance",
            "current_balance",
            "created_at",
            "updated_at",
        ]

    def get_current_balance(self, obj):
        if obj.is_group:
            return float(obj.opening_balance)
        if hasattr(obj, "annotated_dr") and hasattr(obj, "annotated_cr"):
            dr = obj.annotated_dr or Decimal("0.00")
            cr = obj.annotated_cr or Decimal("0.00")
        else:
            from django.db.models import Sum
            dr = (
                obj.journal_lines.filter(journal_entry__status="Posted").aggregate(
                    s=Sum("debit_amount")
                )["s"]
                or Decimal("0.00")
            )
            cr = (
                obj.journal_lines.filter(journal_entry__status="Posted").aggregate(
                    s=Sum("credit_amount")
                )["s"]
                or Decimal("0.00")
            )
        if obj.normal_balance == "Debit":
            return float(obj.opening_balance + dr - cr)
        return float(obj.opening_balance + cr - dr)

    def validate_code(self, value):
        code = value.strip().upper()
        qs = Account.objects.filter(code=code)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                f"Account with code '{code}' already exists."
            )
        return code

    def validate(self, attrs):
        instance = getattr(self, "instance", None)
        parent = attrs.get("parent", instance.parent if instance else None)
        account_type = attrs.get(
            "account_type", instance.account_type if instance else None
        )

        # F-03: Demoting group account with children
        if instance and instance.pk and instance.is_group:
            new_is_group = attrs.get("is_group", instance.is_group)
            if not new_is_group and instance.children.exists():
                raise serializers.ValidationError(
                    {
                        "is_group": f"Cannot set is_group to False because account '{instance.name}' ({instance.code}) has child sub-accounts."
                    }
                )

        if parent:
            # Self parent check
            if instance and parent.pk == instance.pk:
                raise serializers.ValidationError(
                    {"parent": "An account cannot be its own parent."}
                )

            # Circular ancestor check
            curr = parent
            visited = {instance.pk} if instance else set()
            while curr:
                if curr.pk in visited:
                    raise serializers.ValidationError(
                        {
                            "parent": f"Circular account hierarchy detected via '{curr.name}' ({curr.code})."
                        }
                    )
                visited.add(curr.pk)
                curr = curr.parent

            # Parent must be a group account
            if not parent.is_group:
                raise serializers.ValidationError(
                    {
                        "parent": f"Parent account '{parent.name}' ({parent.code}) is a ledger account. Sub-accounts can only be placed under group accounts."
                    }
                )

            # Matching type check
            if parent.account_type != account_type:
                raise serializers.ValidationError(
                    {
                        "parent": f"Parent account type '{parent.account_type}' does not match child account type '{account_type}'."
                    }
                )

        return attrs


def _create_dedicated_gl_account(label: str, start_code: int, opening_balance: Decimal) -> Account:
    """Create a dedicated non-group Asset ledger account under the Cash/Bank parent group."""
    parent_grp = (
        Account.objects.filter(account_type="Assets", is_group=True, is_active=True)
        .order_by("code")
        .first()
    )
    num = start_code
    while Account.objects.filter(code=str(num)).exists():
        num += 1
    return Account.objects.create(
        code=str(num),
        name=label[:150],
        account_type="Assets",
        parent=parent_grp,
        is_group=False,
        is_active=True,
        opening_balance=opening_balance or Decimal("0.00"),
    )


class BankAccountSerializer(serializers.ModelSerializer):
    """
    Serializes Bank Accounts mapped to GL Asset accounts.
    """

    gl_account = serializers.PrimaryKeyRelatedField(
        queryset=Account.objects.filter(is_active=True),
        required=False,
        allow_null=True,
    )
    opening_balance = serializers.DecimalField(
        max_digits=15,
        decimal_places=2,
        required=False,
        default=Decimal("0.00"),
        write_only=True,
    )
    gl_opening_balance = serializers.DecimalField(
        source="gl_account.opening_balance",
        max_digits=15,
        decimal_places=2,
        read_only=True,
    )
    gl_account_code = serializers.CharField(source="gl_account.code", read_only=True)
    gl_account_name = serializers.CharField(source="gl_account.name", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    balance = serializers.SerializerMethodField()
    account_number = serializers.CharField(
        max_length=50,
        write_only=True,
        required=False,
        allow_blank=False,
    )
    account_number_masked = MaskedAccountNumberField(
        source="account_number",
        read_only=True,
    )

    class Meta:
        model = BankAccount
        fields = [
            "id",
            "uuid",
            "name",
            "bank_name",
            "branch_name",
            "account_number",
            "account_number_masked",
            "ifsc_code",
            "account_type",
            "gl_account",
            "gl_account_code",
            "gl_account_name",
            "opening_balance",
            "gl_opening_balance",
            "branch",
            "balance",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "gl_account_code",
            "gl_account_name",
            "gl_opening_balance",
            "branch_name",
            "balance",
            "created_at",
            "updated_at",
        ]

    def get_balance(self, obj):
        if obj.gl_account:
            from django.db.models import Sum
            dr = obj.gl_account.journal_lines.filter(journal_entry__status="Posted").aggregate(s=Sum("debit_amount"))["s"] or Decimal("0.00")
            cr = obj.gl_account.journal_lines.filter(journal_entry__status="Posted").aggregate(s=Sum("credit_amount"))["s"] or Decimal("0.00")
            return float(obj.gl_account.opening_balance + dr - cr)
        return 0.0

    def validate_account_number(self, value):
        current = getattr(self.instance, "account_number", None)
        acc = (reject_masked_account_number(value, current_value=current) or "").strip()
        qs = BankAccount.objects.filter(account_number=acc)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                f"Bank account with account number '{acc}' already exists."
            )
        return acc

    def validate(self, attrs):
        instance = getattr(self, "instance", None)
        if instance is None and not attrs.get("account_number"):
            raise serializers.ValidationError(
                {"account_number": "This field is required."}
            )
        gl = attrs.get("gl_account", instance.gl_account if instance else None)

        if gl:
            if gl.account_type != "Assets":
                raise serializers.ValidationError(
                    {
                        "gl_account": f"Linked GL account '{gl.name}' must be of type 'Assets', not '{gl.account_type}'."
                    }
                )
            if gl.is_group:
                raise serializers.ValidationError(
                    {
                        "gl_account": f"Linked GL account '{gl.name}' is a group account. Bank accounts must link to a ledger account."
                    }
                )

        return attrs

    def create(self, validated_data):
        opening_bal = validated_data.pop("opening_balance", Decimal("0.00"))
        if not validated_data.get("gl_account"):
            label = validated_data.get("name") or validated_data.get("bank_name") or "Bank Account"
            validated_data["gl_account"] = _create_dedicated_gl_account(label, 1121, opening_bal)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        opening_bal = validated_data.pop("opening_balance", None)
        obj = super().update(instance, validated_data)
        if opening_bal is not None and obj.gl_account_id:
            obj.gl_account.opening_balance = opening_bal
            obj.gl_account.save(update_fields=["opening_balance", "updated_at"])
        return obj


class CashAccountSerializer(serializers.ModelSerializer):
    """
    Serializes Cash and Petty Cash Accounts mapped to GL Asset accounts.
    """

    gl_account = serializers.PrimaryKeyRelatedField(
        queryset=Account.objects.filter(is_active=True),
        required=False,
        allow_null=True,
    )
    opening_balance = serializers.DecimalField(
        max_digits=15,
        decimal_places=2,
        required=False,
        default=Decimal("0.00"),
        write_only=True,
    )
    gl_opening_balance = serializers.DecimalField(
        source="gl_account.opening_balance",
        max_digits=15,
        decimal_places=2,
        read_only=True,
    )
    gl_account_code = serializers.CharField(source="gl_account.code", read_only=True)
    gl_account_name = serializers.CharField(source="gl_account.name", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    balance = serializers.SerializerMethodField()

    class Meta:
        model = CashAccount
        fields = [
            "id",
            "uuid",
            "name",
            "custodian",
            "gl_account",
            "gl_account_code",
            "gl_account_name",
            "opening_balance",
            "gl_opening_balance",
            "branch",
            "branch_name",
            "balance",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "gl_account_code",
            "gl_account_name",
            "gl_opening_balance",
            "branch_name",
            "balance",
            "created_at",
            "updated_at",
        ]

    def get_balance(self, obj):
        if obj.gl_account:
            from django.db.models import Sum
            dr = obj.gl_account.journal_lines.filter(journal_entry__status="Posted").aggregate(s=Sum("debit_amount"))["s"] or Decimal("0.00")
            cr = obj.gl_account.journal_lines.filter(journal_entry__status="Posted").aggregate(s=Sum("credit_amount"))["s"] or Decimal("0.00")
            return float(obj.gl_account.opening_balance + dr - cr)
        return 0.0

    def validate_name(self, value):
        name = value.strip()
        qs = CashAccount.objects.filter(name__iexact=name)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                f"Cash account with name '{name}' already exists."
            )
        return name

    def validate(self, attrs):
        instance = getattr(self, "instance", None)
        gl = attrs.get("gl_account", instance.gl_account if instance else None)

        if gl:
            if gl.account_type != "Assets":
                raise serializers.ValidationError(
                    {
                        "gl_account": f"Linked GL account '{gl.name}' must be of type 'Assets', not '{gl.account_type}'."
                    }
                )
            if gl.is_group:
                raise serializers.ValidationError(
                    {
                        "gl_account": f"Linked GL account '{gl.name}' is a group account. Cash accounts must link to a ledger account."
                    }
                )

        return attrs

    def create(self, validated_data):
        opening_bal = validated_data.pop("opening_balance", Decimal("0.00"))
        if not validated_data.get("gl_account"):
            label = validated_data.get("name") or "Cash Account"
            validated_data["gl_account"] = _create_dedicated_gl_account(label, 1111, opening_bal)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        opening_bal = validated_data.pop("opening_balance", None)
        obj = super().update(instance, validated_data)
        if opening_bal is not None and obj.gl_account_id:
            obj.gl_account.opening_balance = opening_bal
            obj.gl_account.save(update_fields=["opening_balance", "updated_at"])
        return obj


class JournalEntryLineSerializer(serializers.ModelSerializer):
    """Serializes individual debit/credit lines of a JournalEntry."""

    line_number = serializers.IntegerField(required=False, allow_null=True)
    account_code = serializers.CharField(source="account.code", read_only=True)
    account_name = serializers.CharField(source="account.name", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)

    class Meta:
        model = JournalEntryLine
        fields = [
            "id",
            "line_number",
            "account",
            "account_code",
            "account_name",
            "debit_amount",
            "credit_amount",
            "description",
            "branch",
            "branch_name",
            "is_reconciled",
            "reconciled_at",
        ]
        read_only_fields = ["id", "account_code", "account_name", "branch_name", "is_reconciled", "reconciled_at"]

    def to_internal_value(self, data):
        # Support account lookup by code, name, or pk
        if isinstance(data, dict) and "account" in data:
            raw_acc = data["account"]
            if isinstance(raw_acc, (str, int)):
                raw_str = str(raw_acc).strip()
                acc = (
                    Account.objects.filter(code__iexact=raw_str).first()
                    or Account.objects.filter(name__iexact=raw_str).first()
                    or (Account.objects.filter(pk=raw_acc).first() if str(raw_acc).isdigit() else None)
                )
                if acc:
                    data = dict(data)
                    data["account"] = acc.id
        return super().to_internal_value(data)

    def validate(self, attrs):
        account = attrs.get("account")
        dr = attrs.get("debit_amount", Decimal("0.00"))
        cr = attrs.get("credit_amount", Decimal("0.00"))

        if account:
            if account.is_group:
                raise serializers.ValidationError(
                    {
                        "account": f"Account '{account.name}' ({account.code}) is a group account. Postings are only permitted to leaf accounts."
                    }
                )
            if not account.is_active:
                raise serializers.ValidationError(
                    {
                        "account": f"Account '{account.name}' ({account.code}) is inactive."
                    }
                )

        if dr < Decimal("0.00") or cr < Decimal("0.00"):
            raise serializers.ValidationError(
                "Debit and Credit amounts must be non-negative."
            )

        if dr > Decimal("0.00") and cr > Decimal("0.00"):
            raise serializers.ValidationError(
                "A line cannot have both a Debit and a Credit amount. Use separate lines."
            )

        if dr == Decimal("0.00") and cr == Decimal("0.00"):
            raise serializers.ValidationError(
                "A line must have either a non-zero Debit or Credit amount."
            )

        return attrs


class JournalEntrySerializer(serializers.ModelSerializer):
    """
    Serializes General Ledger JournalEntry headers with nested lines.
    Protects posted entries against modification and ensures strict double-entry balancing.
    """

    entry_number = serializers.CharField(required=False)
    fiscal_year = serializers.PrimaryKeyRelatedField(
        queryset=FiscalYear.objects.all(), required=False, allow_null=True
    )
    accounting_period = serializers.PrimaryKeyRelatedField(
        queryset=AccountingPeriod.objects.all(), required=False, allow_null=True
    )
    lines = JournalEntryLineSerializer(many=True, required=False)
    fiscal_year_code = serializers.CharField(source="fiscal_year.code", read_only=True)
    accounting_period_name = serializers.CharField(
        source="accounting_period.name", read_only=True
    )
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    posted_by_name = serializers.CharField(source="posted_by.name", read_only=True)
    reversal_of_number = serializers.CharField(
        source="reversal_of.entry_number", read_only=True
    )
    total_debit = serializers.DecimalField(
        max_digits=15, decimal_places=2, read_only=True
    )
    total_credit = serializers.DecimalField(
        max_digits=15, decimal_places=2, read_only=True
    )

    class Meta:
        model = JournalEntry
        fields = [
            "id",
            "uuid",
            "entry_number",
            "entry_type",
            "date",
            "fiscal_year",
            "fiscal_year_code",
            "accounting_period",
            "accounting_period_name",
            "status",
            "narration",
            "lines",
            "total_debit",
            "total_credit",
            "posted_at",
            "posted_by",
            "posted_by_name",
            "reversal_of",
            "reversal_of_number",
            "is_reversed",
            "source_document_type",
            "source_document_id",
            "idempotency_key",
            "branch",
            "branch_name",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "status",
            "posted_at",
            "posted_by",
            "posted_by_name",
            "reversal_of",
            "reversal_of_number",
            "is_reversed",
            "fiscal_year_code",
            "accounting_period_name",
            "branch_name",
            "total_debit",
            "total_credit",
            "created_at",
            "updated_at",
        ]

    def validate(self, attrs):
        instance = getattr(self, "instance", None)

        # Immutability: Posted entries cannot be edited
        if instance and instance.status == "Posted":
            raise serializers.ValidationError(
                "Posted journal entries are immutable and cannot be modified."
            )

        date = attrs.get("date", instance.date if instance else None)
        fy = attrs.get("fiscal_year", instance.fiscal_year if instance else None)
        period = attrs.get(
            "accounting_period", instance.accounting_period if instance else None
        )

        if date and not fy:
            fy = FiscalYear.objects.filter(
                start_date__lte=date, end_date__gte=date, is_closed=False
            ).first()
            if not fy and not FiscalYear.objects.exists():
                # Fresh books: open the fiscal year and period for this date, the same way
                # auto-posted sales/purchase vouchers do, instead of failing on a NULL period.
                from apps.finance.services import get_or_create_financial_period

                fy, period = get_or_create_financial_period(date)
                attrs["accounting_period"] = period
            if not fy:
                fy = FiscalYear.objects.filter(is_closed=False).order_by("-start_date").first()
            if fy:
                attrs["fiscal_year"] = fy

        if date and not period:
            eff_fy = attrs.get("fiscal_year", fy)
            if eff_fy:
                period = AccountingPeriod.objects.filter(
                    fiscal_year=eff_fy, start_date__lte=date, end_date__gte=date, is_locked=False
                ).first()
                if not period and eff_fy.start_date <= date <= eff_fy.end_date:
                    import calendar
                    from datetime import date as dt_date
                    month_start = dt_date(date.year, date.month, 1)
                    _, last_day = calendar.monthrange(date.year, date.month)
                    month_end = dt_date(date.year, date.month, last_day)
                    month_name = date.strftime("%b %Y")
                    fy_start_month = eff_fy.start_date.month
                    p_num = (date.month - fy_start_month) % 12 + 1
                    period, _ = AccountingPeriod.objects.get_or_create(
                        fiscal_year=eff_fy,
                        start_date=month_start,
                        end_date=month_end,
                        defaults={
                            "period_number": p_num,
                            "name": month_name,
                            "is_locked": False,
                        },
                    )
            if period:
                attrs["accounting_period"] = period

        if date and fy:
            if not (fy.start_date <= date <= fy.end_date):
                raise serializers.ValidationError(
                    {
                        "date": f"Transaction date {date} does not fall within fiscal year '{fy.code}' ({fy.start_date} to {fy.end_date})."
                    }
                )
        if date and period:
            if not (period.start_date <= date <= period.end_date):
                raise serializers.ValidationError(
                    {
                        "date": f"Transaction date {date} does not fall within accounting period '{period.name}' ({period.start_date} to {period.end_date})."
                    }
                )
            if fy and period.fiscal_year_id != fy.id:
                raise serializers.ValidationError(
                    {
                        "accounting_period": f"Period '{period.name}' does not belong to fiscal year '{fy.code}'."
                    }
                )

        lines = attrs.get("lines")
        if lines:
            total_dr = sum((Decimal(str(l.get("debit_amount", 0))) for l in lines), Decimal("0.00"))
            total_cr = sum((Decimal(str(l.get("credit_amount", 0))) for l in lines), Decimal("0.00"))
            if total_dr != total_cr:
                diff = abs(total_dr - total_cr)
                raise serializers.ValidationError(
                    {
                        "non_field_errors": [
                            f"Double-entry not balanced: Total Debit (₹{total_dr}) must equal Total Credit (₹{total_cr}). Difference: ₹{diff}."
                        ]
                    }
                )

        return attrs

    def create(self, validated_data):
        lines_data = validated_data.pop("lines", [])

        # Auto-generate entry number if not provided
        if not validated_data.get("entry_number"):
            validated_data["entry_number"] = FinanceSequence.next_code("JV")

        entry = JournalEntry.objects.create(**validated_data)

        for idx, line_data in enumerate(lines_data, start=1):
            if not line_data.get("line_number"):
                line_data["line_number"] = idx
            JournalEntryLine.objects.create(journal_entry=entry, **line_data)

        return entry

    def update(self, instance, validated_data):
        if instance.status == "Posted":
            raise serializers.ValidationError(
                "Posted journal entries are immutable and cannot be updated."
            )

        lines_data = validated_data.pop("lines", None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if lines_data is not None:
            instance.lines.all().delete()
            for idx, line_data in enumerate(lines_data, start=1):
                if not line_data.get("line_number"):
                    line_data["line_number"] = idx
        return instance


class PaymentBatchItemSerializer(serializers.ModelSerializer):
    """
    Serializes individual PaymentBatchItem instructions for API list and detail responses.

    Security & Privacy Controls:
    - Never exposes ciphertext (`snapshot_account_number_encrypted`).
    - Never exposes HMAC blind index (`snapshot_account_number_hash`).
    - Exposes only the server-masked display value (`snapshot_account_number_masked`).
    - Decryption is strictly barred from standard API serializers.
    """

    purchase_bill_code = serializers.CharField(
        source="purchase_bill.code", read_only=True
    )
    supplier_name = serializers.CharField(
        source="supplier.name", read_only=True
    )
    supplier_code = serializers.CharField(
        source="supplier.code", read_only=True
    )
    batch_number = serializers.CharField(
        source="batch.batch_number", read_only=True
    )

    class Meta:
        model = PaymentBatchItem
        fields = [
            "id",
            "batch",
            "batch_number",
            "instruction_reference",
            "purchase_bill",
            "purchase_bill_code",
            "supplier",
            "supplier_code",
            "supplier_name",
            "supplier_bank_account",
            "amount",
            "status",
            "bank_utr_number",
            "settled_at",
            "failure_reason",
            "snapshot_beneficiary_name",
            "snapshot_account_number_masked",
            "snapshot_ifsc_code",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "batch_number",
            "instruction_reference",
            "purchase_bill_code",
            "supplier_code",
            "supplier_name",
            "bank_utr_number",
            "settled_at",
            "failure_reason",
            "snapshot_beneficiary_name",
            "snapshot_account_number_masked",
            "snapshot_ifsc_code",
            "created_at",
            "updated_at",
        ]


class PaymentBatchSerializer(serializers.ModelSerializer):
    """
    Serializes PaymentBatch headers with nested payment items.
    Read-only audit fields ensure financial state integrity.
    """

    company_bank_account_name = serializers.CharField(
        source="company_bank_account.name", read_only=True
    )
    approved_by_name = serializers.CharField(
        source="approved_by.name", read_only=True
    )
    exported_by_name = serializers.CharField(
        source="exported_by.name", read_only=True
    )
    recalled_by_name = serializers.CharField(
        source="recalled_by.name", read_only=True
    )
    items = PaymentBatchItemSerializer(many=True, read_only=True)

    class Meta:
        model = PaymentBatch
        fields = [
            "id",
            "uuid",
            "batch_number",
            "company_bank_account",
            "company_bank_account_name",
            "payment_method",
            "status",
            "total_amount",
            "item_count",
            "approved_by",
            "approved_by_name",
            "approved_at",
            "exported_by",
            "exported_by_name",
            "exported_at",
            "export_count",
            "bank_reference",
            "recalled_by",
            "recalled_by_name",
            "recalled_at",
            "recall_reason",
            "notes",
            "items",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "batch_number",
            "company_bank_account_name",
            "total_amount",
            "item_count",
            "approved_by",
            "approved_by_name",
            "approved_at",
            "exported_by",
            "exported_by_name",
            "exported_at",
            "export_count",
            "recalled_by",
            "recalled_by_name",
            "recalled_at",
            "items",
            "created_at",
            "updated_at",
        ]

