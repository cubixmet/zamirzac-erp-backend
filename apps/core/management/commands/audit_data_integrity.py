"""
Read-only management command to inspect database integrity without modifying any records.
Reports:
1. Posted PurchaseBills missing a JournalEntry or StockMovement.
2. Branches with null latitude or longitude (where geofence validation would be skipped).
"""

import os

from django.core.management.base import BaseCommand
from django.db.models import Q

from apps.catalog.models import StockMovement
from apps.core.models import Branch, CompanyDocument
from apps.core.serializers import ALLOWED_DOCUMENT_EXTENSIONS
from apps.finance.models import JournalEntry
from apps.purchases.models import PurchaseBill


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
