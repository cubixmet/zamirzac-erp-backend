"""
Django admin registrations for Finance application.
Step 1: Core Financial Infrastructure + Audit Remediation.
Step 2: General Ledger Double-Entry Engine.
"""

from django.contrib import admin

from apps.finance.models import (
    Account,
    AccountingPeriod,
    BankAccount,
    CashAccount,
    FinanceSequence,
    FiscalYear,
    JournalEntry,
    JournalEntryLine,
    PaymentBatch,
    PaymentBatchItem,
)


@admin.register(FinanceSequence)
class FinanceSequenceAdmin(admin.ModelAdmin):
    list_display = ["prefix", "last_number"]


@admin.register(FiscalYear)
class FiscalYearAdmin(admin.ModelAdmin):
    list_display = ["code", "name", "start_date", "end_date", "is_closed"]
    list_filter = ["is_closed"]
    search_fields = ["code", "name"]


@admin.register(AccountingPeriod)
class AccountingPeriodAdmin(admin.ModelAdmin):
    list_display = [
        "fiscal_year",
        "period_number",
        "name",
        "start_date",
        "end_date",
        "is_locked",
    ]
    list_filter = ["is_locked", "fiscal_year"]
    search_fields = ["name", "fiscal_year__code"]


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = [
        "code",
        "name",
        "account_type",
        "parent",
        "is_group",
        "is_active",
        "opening_balance",
    ]
    list_filter = ["account_type", "is_group", "is_active"]
    search_fields = ["code", "name"]


@admin.register(BankAccount)
class BankAccountAdmin(admin.ModelAdmin):
    list_display = [
        "name",
        "bank_name",
        "account_number",
        "account_type",
        "gl_account",
        "is_active",
    ]
    list_filter = ["account_type", "is_active"]
    search_fields = ["name", "bank_name", "account_number"]


@admin.register(CashAccount)
class CashAccountAdmin(admin.ModelAdmin):
    list_display = ["name", "custodian", "gl_account", "branch", "is_active"]
    list_filter = ["is_active"]
    search_fields = ["name", "custodian"]


class JournalEntryLineInline(admin.TabularInline):
    model = JournalEntryLine
    extra = 0
    fields = [
        "line_number",
        "account",
        "debit_amount",
        "credit_amount",
        "description",
        "branch",
    ]


@admin.register(JournalEntry)
class JournalEntryAdmin(admin.ModelAdmin):
    list_display = [
        "entry_number",
        "entry_type",
        "date",
        "fiscal_year",
        "accounting_period",
        "status",
        "is_reversed",
        "posted_at",
    ]
    list_filter = ["status", "entry_type", "is_reversed", "fiscal_year"]
    search_fields = ["entry_number", "narration"]
    inlines = [JournalEntryLineInline]
    readonly_fields = [
        "posted_at",
        "posted_by",
        "reversal_of",
        "is_reversed",
    ]


class PaymentBatchItemInline(admin.TabularInline):
    model = PaymentBatchItem
    extra = 0
    fields = [
        "instruction_reference",
        "purchase_bill",
        "supplier",
        "amount",
        "status",
        "bank_utr_number",
    ]
    readonly_fields = ["instruction_reference"]


@admin.register(PaymentBatch)
class PaymentBatchAdmin(admin.ModelAdmin):
    list_display = [
        "batch_number",
        "company_bank_account",
        "payment_method",
        "status",
        "item_count",
        "total_amount",
        "created_at",
    ]
    list_filter = ["status", "payment_method", "company_bank_account"]
    search_fields = ["batch_number", "bank_reference"]
    inlines = [PaymentBatchItemInline]
    readonly_fields = [
        "batch_number",
        "created_at",
        "updated_at",
        "approved_at",
        "exported_at",
        "recalled_at",
    ]


@admin.register(PaymentBatchItem)
class PaymentBatchItemAdmin(admin.ModelAdmin):
    list_display = [
        "instruction_reference",
        "batch",
        "purchase_bill",
        "supplier",
        "amount",
        "status",
        "bank_utr_number",
    ]
    list_filter = ["status", "batch__status"]
    search_fields = [
        "instruction_reference",
        "purchase_bill__code",
        "supplier__name",
        "bank_utr_number",
    ]
    readonly_fields = ["instruction_reference", "created_at", "updated_at"]

