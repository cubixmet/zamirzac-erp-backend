"""Tests for the read-only audit_data_integrity management command."""

from datetime import date
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command

from apps.catalog.models import Category, Item, StockMovement, UnitOfMeasure
from apps.core.models import Branch, CompanyDocument
from apps.finance.models import AccountingPeriod, FiscalYear, JournalEntry
from apps.parties.models import Supplier
from apps.purchases.models import PurchaseBill


@pytest.mark.django_db
def test_audit_data_integrity_reports_anomalies_without_mutating_db():
    fy = FiscalYear.objects.create(
        code="FY2026-27",
        name="FY 2026-27",
        start_date=date(2026, 4, 1),
        end_date=date(2027, 3, 31),
    )
    period = AccountingPeriod.objects.create(
        fiscal_year=fy,
        period_number=7,
        name="Oct-2026",
        start_date=date(2026, 10, 1),
        end_date=date(2026, 10, 31),
    )
    branch_ok = Branch.objects.create(
        code="BR-OK",
        name="Branch With Geo",
        latitude=Decimal("11.258800"),
        longitude=Decimal("75.780400"),
    )
    Branch.objects.create(
        code="BR-NOGEO",
        name="Branch Missing Geo",
        latitude=None,
        longitude=None,
    )

    sup = Supplier.objects.create(code="SUP-AUD", name="Audit Supplier")
    cat = Category.objects.create(name="Audit Cat", slug="audit-cat")
    uom = UnitOfMeasure.objects.create(code="PCS", name="Pieces")
    item = Item.objects.create(
        code="ITEM-AUD",
        name="Audit Item",
        item_type="Raw Material",
        category=cat,
        uom=uom,
    )

    bill_missing = PurchaseBill.objects.create(
        code="BILL-NO-GL",
        supplier=sup,
        branch=branch_ok,
        bill_date=date(2026, 10, 15),
        stage="Posted",
    )
    bill_ok = PurchaseBill.objects.create(
        code="BILL-WITH-GL",
        supplier=sup,
        branch=branch_ok,
        bill_date=date(2026, 10, 15),
        stage="Posted",
    )
    JournalEntry.objects.create(
        entry_number="JE-AUD-1",
        date=date(2026, 10, 15),
        fiscal_year=fy,
        accounting_period=period,
        source_document_type="PurchaseBill",
        source_document_id=bill_ok.id,
        idempotency_key=f"PURCHASE-BILL-{bill_ok.id}",
        status="Posted",
    )
    StockMovement.objects.create(
        item=item,
        branch=branch_ok,
        movement_type="Purchase Receipt",
        direction="IN",
        quantity=Decimal("5.0000"),
        reference_document=bill_ok.code,
    )

    CompanyDocument.objects.create(code="DOC-OK-1", name="invoice.pdf", category="Other")
    CompanyDocument.objects.create(code="DOC-BAD-1", name="legacy.html", category="Other")

    out = StringIO()
    call_command("audit_data_integrity", stdout=out)
    text = out.getvalue()

    assert "Total Posted PurchaseBills: 2" in text
    assert "Posted PurchaseBills missing GL or StockMovement: 1" in text
    assert f"id={bill_missing.id} code=BILL-NO-GL" in text
    assert "BILL-WITH-GL" not in text

    assert "Total Branches: 2" in text
    assert "Branches with null latitude or longitude: 1" in text
    assert "code=BR-NOGEO" in text
    assert "BR-OK" not in text

    assert "Total CompanyDocuments: 2" in text
    assert "Documents with disallowed extensions: 1" in text
    assert "code=DOC-BAD-1" in text
    assert "DOC-OK-1" not in text

    # Strictly read-only: no GL or stock rows created for bill_missing
    assert JournalEntry.objects.count() == 1
    assert StockMovement.objects.count() == 1
