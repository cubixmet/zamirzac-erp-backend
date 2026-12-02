"""
Read-only management command to inspect database integrity without modifying any records.
Reports:
1. Posted PurchaseBills missing a JournalEntry or StockMovement.
2. Branches with null latitude or longitude (where geofence validation would be skipped).
3. CompanyDocuments with disallowed file extensions.
4. PayrollRuns sharing the same normalized month under different spellings or codes.
5. Duplicate PayrollSlips for the same employee and payroll run.
6. Active Users with no linked active Employee profile.
"""

from collections import defaultdict
from decimal import Decimal
import os
import re

from django.core.management.base import BaseCommand
from django.db.models import Count, F, Q, Sum

from apps.catalog.models import StockMovement
from apps.core.models import Branch, CompanyDocument, User
from apps.core.serializers import ALLOWED_DOCUMENT_EXTENSIONS
from apps.finance.models import JournalEntry, JournalEntryLine
from apps.hr.models import Employee, PayrollRun, PayrollSlip
from apps.purchases.models import PurchaseBill
from apps.sales.models import CustomerPayment, Quotation, SalesInvoice


_MONTH_NAMES = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}


def _normalize_payroll_month_key(run: PayrollRun) -> str:
    """Normalize a PayrollRun month/code pair to YYYY-MM when possible."""
    tokens = re.findall(r"[A-Za-z]+|\d+", (run.month or "").lower())
    year: int | None = None
    month_num: int | None = None
    for tok in tokens:
        if tok.isdigit() and len(tok) == 4:
            year = int(tok)
        elif tok in _MONTH_NAMES:
            month_num = _MONTH_NAMES[tok]

    if year is None or month_num is None:
        m = re.search(r"PR-(\d{4})-(\d{2})", (run.code or "").upper())
        if m:
            year = year or int(m.group(1))
            month_num = month_num or int(m.group(2))

    if year is not None and month_num is not None:
        return f"{year:04d}-{month_num:02d}"
    return (run.month or run.code or f"run-{run.id}").strip().lower()


class Command(BaseCommand):
    help = "Read-only audit of Posted PurchaseBills missing GL/stock entries and Branches missing geofence coordinates."
    requires_migrations_checks = False

    def handle(self, *args, **options):
        posted_bills = list(PurchaseBill.objects.filter(stage="Posted").order_by("id"))
        bill_ids = [b.id for b in posted_bills]
        bill_codes = [b.code for b in posted_bills if b.code]

        gl_by_doc = set(
            JournalEntry.objects.filter(
                source_document_type="PurchaseBill",
                source_document_id__in=bill_ids,
            ).values_list("source_document_id", flat=True)
        )
        gl_by_key = set(
            JournalEntry.objects.filter(
                idempotency_key__in=[f"PURCHASE-BILL-{bid}" for bid in bill_ids]
            ).values_list("idempotency_key", flat=True)
        )
        mov_refs = set(
            StockMovement.objects.filter(
                reference_document__in=bill_codes
            ).values_list("reference_document", flat=True)
        )

        unposted_anomalies = []
        for bill in posted_bills:
            has_gl = (bill.id in gl_by_doc) or (f"PURCHASE-BILL-{bill.id}" in gl_by_key)
            has_mov = bool(bill.code) and (bill.code in mov_refs)
            if not has_gl or not has_mov:
                unposted_anomalies.append((bill, has_gl, has_mov))

        self.stdout.write("=== Posted PurchaseBills Integrity Check (Read-Only) ===")
        self.stdout.write(f"Total Posted PurchaseBills: {len(posted_bills)}")
        self.stdout.write(f"Posted PurchaseBills missing GL or StockMovement: {len(unposted_anomalies)}")
        for bill, has_gl, has_mov in unposted_anomalies:
            self.stdout.write(
                f"  - id={bill.id} code={bill.code} date={bill.bill_date} "
                f"has_gl={has_gl} has_stock_movement={has_mov}"
            )

        total_branches = Branch.objects.count()
        missing_geo = list(
            Branch.objects.filter(Q(latitude__isnull=True) | Q(longitude__isnull=True)).order_by("id")
        )
        self.stdout.write("=== Branch Geofence Coordinates Check (Read-Only) ===")
        self.stdout.write(f"Total Branches: {total_branches}")
        self.stdout.write(f"Branches with null latitude or longitude: {len(missing_geo)}")
        for branch in missing_geo:
            self.stdout.write(
                f"  - id={branch.id} code={branch.code} name={branch.name} "
                f"is_active={branch.is_active} lat={branch.latitude} lng={branch.longitude}"
            )

        all_docs = list(CompanyDocument.objects.order_by("id"))
        disallowed_docs = []
        for doc in all_docs:
            candidate = (doc.file.name if doc.file else "") or doc.name or ""
            _, ext = os.path.splitext(candidate.strip().lower())
            if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
                disallowed_docs.append((doc, ext))

        self.stdout.write("=== CompanyDocument Extension Check (Read-Only) ===")
        self.stdout.write(f"Total CompanyDocuments: {len(all_docs)}")
        self.stdout.write(f"Documents with disallowed extensions: {len(disallowed_docs)}")
        for doc, ext in disallowed_docs:
            self.stdout.write(
                f"  - id={doc.id} code={doc.code} name={doc.name} ext={ext or 'none'}"
            )

        runs = list(PayrollRun.objects.order_by("id"))
        runs_by_norm_month: dict[str, list[PayrollRun]] = defaultdict(list)
        for run in runs:
            runs_by_norm_month[_normalize_payroll_month_key(run)].append(run)
        duplicate_month_runs = {k: v for k, v in runs_by_norm_month.items() if len(v) > 1}

        self.stdout.write("=== PayrollRun Duplicate Month Variants Check (Read-Only) ===")
        self.stdout.write(f"Total PayrollRuns: {len(runs)}")
        self.stdout.write(f"Normalized months with multiple PayrollRuns: {len(duplicate_month_runs)}")
        for norm_key, group in sorted(duplicate_month_runs.items()):
            details = ", ".join(f"id={r.id}(code={r.code}, month={r.month!r})" for r in group)
            self.stdout.write(f"  - normalized_month={norm_key}: {details}")

        dup_slip_groups = list(
            PayrollSlip.objects.values("payroll_run_id", "employee_id")
            .annotate(slip_count=Count("id"))
            .filter(slip_count__gt=1)
            .order_by("payroll_run_id", "employee_id")
        )
        self.stdout.write("=== PayrollSlip Duplicate Per Employee & Run Check (Read-Only) ===")
        self.stdout.write(f"Duplicate (payroll_run, employee) slip groups: {len(dup_slip_groups)}")
        for grp in dup_slip_groups:
            codes = list(
                PayrollSlip.objects.filter(
                    payroll_run_id=grp["payroll_run_id"],
                    employee_id=grp["employee_id"],
                ).values_list("code", flat=True)
            )
            self.stdout.write(
                f"  - payroll_run_id={grp['payroll_run_id']} employee_id={grp['employee_id']} "
                f"count={grp['slip_count']} codes={codes}"
            )

        active_emps = list(Employee.objects.filter(is_active=True).values("email", "name"))
        emp_emails = {(e["email"] or "").strip().lower() for e in active_emps if (e["email"] or "").strip()}
        emp_names = {(e["name"] or "").strip().lower() for e in active_emps if (e["name"] or "").strip()}
        active_users = list(User.objects.filter(is_active=True).order_by("id"))
        unlinked_users = [
            u
            for u in active_users
            if ((u.email or "").strip().lower() not in emp_emails)
            and ((u.name or "").strip().lower() not in emp_names)
        ]
        self.stdout.write("=== Users Without Linked Active Employee Check (Read-Only) ===")
        self.stdout.write(f"Total active Users: {len(active_users)}")
        self.stdout.write(f"Active Users with no linked Employee: {len(unlinked_users)}")
        for u in unlinked_users:
            self.stdout.write(
                f"  - id={u.id} email={u.email} name={u.name!r} is_superuser={u.is_superuser}"
            )

        # 7. Invoices overpaid beyond rounding (< 1.00 rupee allowance)
        overpaid_invoices = list(
            SalesInvoice.objects.filter(
                received_amount__gt=F("total_amount") + Decimal("1.00")
            ).order_by("id")
        )
        self.stdout.write("=== SalesInvoice Overpayment (> total + 1.00) Check (Read-Only) ===")
        self.stdout.write(f"Overpaid SalesInvoices: {len(overpaid_invoices)}")
        for inv in overpaid_invoices:
            self.stdout.write(
                f"  - id={inv.id} code={inv.code} total={inv.total_amount} received={inv.received_amount}"
            )

        # 8. Invoices whose sum of Cleared CustomerPayments differs from received_amount
        cleared_sums = {
            row["invoice_id"]: row["cleared_total"] or Decimal("0.00")
            for row in CustomerPayment.objects.filter(
                invoice__isnull=False, status="Cleared"
            )
            .values("invoice_id")
            .annotate(cleared_total=Sum("amount"))
        }
        all_invoices = list(SalesInvoice.objects.order_by("id"))
        mismatched_inv_payments = []
        for inv in all_invoices:
            cleared_sum = cleared_sums.get(inv.id, Decimal("0.00"))
            rec = inv.received_amount or Decimal("0.00")
            if cleared_sum != rec:
                mismatched_inv_payments.append((inv, rec, cleared_sum))
        self.stdout.write("=== SalesInvoice Received vs Cleared CustomerPayments Check (Read-Only) ===")
        self.stdout.write(f"Total SalesInvoices: {len(all_invoices)}")
        self.stdout.write(
            f"Invoices where received_amount != cleared CustomerPayment sum: {len(mismatched_inv_payments)}"
        )
        for inv, rec, cleared_sum in mismatched_inv_payments:
            self.stdout.write(
                f"  - id={inv.id} code={inv.code} received_amount={rec} cleared_payment_sum={cleared_sum}"
            )

        # 9. Quotations converted to multiple invoices
        dup_quote_groups = list(
            SalesInvoice.objects.filter(quotation__isnull=False)
            .values("quotation_id")
            .annotate(inv_count=Count("id"))
            .filter(inv_count__gt=1)
            .order_by("quotation_id")
        )
        self.stdout.write("=== Quotation Multiple Conversions Check (Read-Only) ===")
        self.stdout.write(f"Quotations converted more than once: {len(dup_quote_groups)}")
        for grp in dup_quote_groups:
            qt = Quotation.objects.filter(pk=grp["quotation_id"]).first()
            inv_codes = list(
                SalesInvoice.objects.filter(quotation_id=grp["quotation_id"]).values_list(
                    "code", flat=True
                )
            )
            self.stdout.write(
                f"  - quotation_id={grp['quotation_id']} code={qt.code if qt else 'unknown'} "
                f"count={grp['inv_count']} invoices={inv_codes}"
            )

        # 10. GL-eligible SalesInvoices missing a JournalEntry
        gl_eligible_invoices = list(
            SalesInvoice.objects.filter(
                is_non_gst=False,
                status__in=["Pending", "Partial", "Paid"],
                total_amount__gt=Decimal("0.00"),
            ).order_by("id")
        )
        gl_inv_ids = [inv.id for inv in gl_eligible_invoices]
        inv_gl_by_doc = set(
            JournalEntry.objects.filter(
                source_document_type="SalesInvoice",
                source_document_id__in=gl_inv_ids,
            ).values_list("source_document_id", flat=True)
        )
        inv_gl_by_key = set(
            JournalEntry.objects.filter(
                idempotency_key__in=[f"SALES-INV-{iid}" for iid in gl_inv_ids]
            ).values_list("idempotency_key", flat=True)
        )
        missing_gl_invoices = [
            inv
            for inv in gl_eligible_invoices
            if (inv.id not in inv_gl_by_doc) and (f"SALES-INV-{inv.id}" not in inv_gl_by_key)
        ]
        self.stdout.write("=== GL-Eligible SalesInvoices Missing JournalEntry Check (Read-Only) ===")
        self.stdout.write(f"Total GL-eligible SalesInvoices: {len(gl_eligible_invoices)}")
        self.stdout.write(f"GL-eligible SalesInvoices missing JournalEntry: {len(missing_gl_invoices)}")
        for inv in missing_gl_invoices:
            self.stdout.write(
                f"  - id={inv.id} code={inv.code} status={inv.status} total={inv.total_amount}"
            )

        # 11. PurchaseBills where paid_amount / balance_amount disagree with payment_status
        all_bills = list(PurchaseBill.objects.order_by("id"))
        bill_payment_mismatches = []
        for bill in all_bills:
            total = bill.total_amount or Decimal("0.00")
            paid = bill.paid_amount or Decimal("0.00")
            balance = bill.balance_amount or Decimal("0.00")
            expected_balance = max(Decimal("0.00"), total - paid)
            if paid >= total and total > Decimal("0.00"):
                allowed_statuses = {"Paid"}
            elif paid > Decimal("0.00"):
                allowed_statuses = {"Partial"}
            else:
                allowed_statuses = {"Pending", "Overdue"}
            if (
                balance != expected_balance
                or paid < Decimal("0.00")
                or paid > total
                or bill.payment_status not in allowed_statuses
            ):
                bill_payment_mismatches.append((bill, total, paid, balance, expected_balance))
        self.stdout.write("=== PurchaseBill Payment Status vs Amounts Check (Read-Only) ===")
        self.stdout.write(f"Total PurchaseBills: {len(all_bills)}")
        self.stdout.write(
            f"PurchaseBills with paid/balance/payment_status mismatch: {len(bill_payment_mismatches)}"
        )
        for bill, total, paid, balance, expected_balance in bill_payment_mismatches:
            self.stdout.write(
                f"  - id={bill.id} code={bill.code} stage={bill.stage} "
                f"payment_status={bill.payment_status} total={total} paid={paid} "
                f"balance={balance} expected_balance={expected_balance}"
            )

        # 12. SalesInvoices with received_amount > 0 and no Cleared CustomerPayment or receipt JournalEntry
        received_invoices = list(
            SalesInvoice.objects.filter(received_amount__gt=Decimal("0.00")).order_by("id")
        )
        cleared_payments = list(
            CustomerPayment.objects.filter(
                invoice_id__in=[inv.id for inv in received_invoices],
                status="Cleared",
            )
        )
        payments_by_inv: dict[int, list[int]] = defaultdict(list)
        for pay in cleared_payments:
            if pay.invoice_id:
                payments_by_inv[pay.invoice_id].append(pay.id)

        all_cleared_pay_ids = [pay.id for pay in cleared_payments]
        pay_gl_by_doc = set(
            JournalEntry.objects.filter(
                source_document_type="CustomerPayment",
                source_document_id__in=all_cleared_pay_ids,
            ).values_list("source_document_id", flat=True)
        )
        pay_gl_by_key = set(
            JournalEntry.objects.filter(
                idempotency_key__in=[f"CUST-PAY-{pid}" for pid in all_cleared_pay_ids]
            ).values_list("idempotency_key", flat=True)
        )
        invoices_missing_receipt_gl = []
        for inv in received_invoices:
            pids = payments_by_inv.get(inv.id, [])
            has_payment = bool(pids)
            has_gl = any(
                (pid in pay_gl_by_doc) or (f"CUST-PAY-{pid}" in pay_gl_by_key)
                for pid in pids
            )
            if not has_payment or not has_gl:
                invoices_missing_receipt_gl.append((inv, has_payment, has_gl))
        self.stdout.write(
            "=== SalesInvoice Received > 0 Missing Cleared Payment or Receipt GL Check (Read-Only) ==="
        )
        self.stdout.write(f"Total SalesInvoices with received_amount > 0: {len(received_invoices)}")
        self.stdout.write(
            f"SalesInvoices with received_amount > 0 missing cleared payment or GL receipt: {len(invoices_missing_receipt_gl)}"
        )
        for inv, has_payment, has_gl in invoices_missing_receipt_gl:
            self.stdout.write(
                f"  - id={inv.id} code={inv.code} received_amount={inv.received_amount} "
                f"has_cleared_payment={has_payment} has_receipt_gl={has_gl}"
            )

        # 13. PurchaseBills with paid_amount > 0 and no payment JournalEntry debiting 2110
        paid_bills = list(
            PurchaseBill.objects.filter(paid_amount__gt=Decimal("0.00")).order_by("id")
        )
        bill_debit_2110_ids = set(
            JournalEntryLine.objects.filter(
                account__code="2110",
                debit_amount__gt=Decimal("0.00"),
                journal_entry__source_document_type__in=["PurchaseBill", "SupplierPayment"],
                journal_entry__source_document_id__isnull=False,
            ).values_list("journal_entry__source_document_id", flat=True)
        )
        paid_bills_no_gl = [bill for bill in paid_bills if bill.id not in bill_debit_2110_ids]
        self.stdout.write("=== PurchaseBill Paid > 0 Missing Debit-2110 Payment GL Check (Read-Only) ===")
        self.stdout.write(f"Total PurchaseBills with paid_amount > 0: {len(paid_bills)}")
        self.stdout.write(
            f"PurchaseBills with paid_amount > 0 missing payment GL (debit 2110): {len(paid_bills_no_gl)}"
        )
        for bill in paid_bills_no_gl:
            self.stdout.write(
                f"  - id={bill.id} code={bill.code} stage={bill.stage} paid_amount={bill.paid_amount}"
            )

        # 14. Manual Debit 2110 / Credit bank-or-cash JournalEntries not linked to any bill
        debit_2110_je_ids = set(
            JournalEntryLine.objects.filter(
                account__code="2110",
                debit_amount__gt=Decimal("0.00"),
            ).values_list("journal_entry_id", flat=True)
        )
        credit_cash_bank_je_ids = set(
            JournalEntryLine.objects.filter(credit_amount__gt=Decimal("0.00"))
            .filter(
                Q(account__code__in=["1110", "1120"])
                | Q(account__bank_accounts__isnull=False)
                | Q(account__cash_accounts__isnull=False)
            )
            .values_list("journal_entry_id", flat=True)
        )
        manual_supplier_payment_jes = list(
            JournalEntry.objects.filter(id__in=(debit_2110_je_ids & credit_cash_bank_je_ids))
            .exclude(
                source_document_type__in=["PurchaseBill", "SupplierPayment"],
                source_document_id__isnull=False,
            )
            .order_by("id")
        )
        self.stdout.write("=== Manual Debit 2110 / Credit Bank-or-Cash Unlinked JournalEntries (Read-Only) ===")
        self.stdout.write(
            f"Manual Debit 2110 / Credit bank-or-cash entries not linked to any bill: {len(manual_supplier_payment_jes)}"
        )
        for je in manual_supplier_payment_jes:
            self.stdout.write(
                f"  - id={je.id} entry_number={je.entry_number} date={je.date} "
                f"status={je.status} source_document_type={je.source_document_type!r}"
            )
