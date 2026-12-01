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
import os
import re

from django.core.management.base import BaseCommand
from django.db.models import Count, Q

from apps.catalog.models import StockMovement
from apps.core.models import Branch, CompanyDocument, User
from apps.core.serializers import ALLOWED_DOCUMENT_EXTENSIONS
from apps.finance.models import JournalEntry
from apps.hr.models import Employee, PayrollRun, PayrollSlip
from apps.purchases.models import PurchaseBill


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
