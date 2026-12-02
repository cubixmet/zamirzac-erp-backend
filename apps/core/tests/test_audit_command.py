"""Tests for the read-only audit_data_integrity management command."""

from datetime import date
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command

from apps.catalog.models import Category, Item, StockMovement, UnitOfMeasure
from apps.core.models import Branch, CompanyDocument, User
from apps.finance.models import Account, AccountingPeriod, FiscalYear, JournalEntry, JournalEntryLine
from apps.hr.models import Department, Designation, Employee, PayrollRun, PayrollSlip
from apps.parties.models import Customer, Supplier
from apps.purchases.models import PurchaseBill
from apps.sales.models import CustomerPayment, Quotation, SalesInvoice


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

    # HR integrity fixtures: duplicate month runs, duplicate slips, and unlinked active user
    dept = Department.objects.create(name="Audit Dept", code="AUD")
    desig = Designation.objects.create(title="Audit Exec", code="AX", department=dept)
    emp_linked = Employee.objects.create(
        code="EMP-AUD-1",
        name="Linked User",
        email="staff_ok@zamirzac.com",
        department=dept,
        designation=desig,
    )
    User.objects.create_user(email="staff_ok@zamirzac.com", name="Linked User", password="Password123!")
    orphan_user = User.objects.create_user(email="unlinked@zamirzac.com", name="Orphan Audit", password="Password123!")

    run_oct_short = PayrollRun.objects.create(code="PR-OCT-1", month="Oct 2026", status="Draft")
    PayrollRun.objects.create(code="PR-2026-10", month="October 2026", status="Draft")
    PayrollSlip.objects.create(code="PS-DUP-1", payroll_run=run_oct_short, employee=emp_linked, month="Oct 2026")
    PayrollSlip.objects.create(code="PS-DUP-2", payroll_run=run_oct_short, employee=emp_linked, month="Oct 2026")

    # Sales & Purchase payment consistency fixtures
    cust = Customer.objects.create(code="CUST-AUD", name="Audit Customer")
    qt_dup = Quotation.objects.create(
        code="QT-AUD-DUP", customer=cust, branch=branch_ok, quotation_date=date(2026, 10, 15), status="Converted"
    )
    inv_overpaid = SalesInvoice.objects.create(
        code="INV-AUD-OVER",
        customer=cust,
        branch=branch_ok,
        quotation=qt_dup,
        invoice_date=date(2026, 10, 15),
        status="Paid",
        total_amount=Decimal("100.00"),
        received_amount=Decimal("105.00"),
        balance_amount=Decimal("0.00"),
        is_non_gst=False,
    )
    SalesInvoice.objects.create(
        code="INV-AUD-DUP2",
        customer=cust,
        branch=branch_ok,
        quotation=qt_dup,
        invoice_date=date(2026, 10, 15),
        status="Pending",
        total_amount=Decimal("200.00"),
        received_amount=Decimal("0.00"),
        balance_amount=Decimal("200.00"),
        is_non_gst=True,
    )
    CustomerPayment.objects.create(
        code="RCPT-AUD-1",
        customer=cust,
        invoice=inv_overpaid,
        payment_date=date(2026, 10, 15),
        amount=Decimal("50.00"),
        status="Cleared",
    )
    PurchaseBill.objects.create(
        code="BILL-PAY-MISMATCH",
        supplier=sup,
        branch=branch_ok,
        bill_date=date(2026, 10, 16),
        stage="Draft",
        payment_status="Pending",
        total_amount=Decimal("500.00"),
        paid_amount=Decimal("200.00"),
        balance_amount=Decimal("400.00"),
    )

    # Manual Debit 2110 / Credit 1120 journal entry unlinked to any bill
    acct_creditors = Account.objects.create(code="2110", name="Sundry Creditors", account_type="Liabilities")
    acct_bank = Account.objects.create(code="1120", name="Bank Accounts", account_type="Assets")
    manual_je = JournalEntry.objects.create(
        entry_number="JE-MAN-SUP-1",
        entry_type="Payment",
        date=date(2026, 10, 16),
        fiscal_year=fy,
        accounting_period=period,
        status="Posted",
        narration="Manual supplier payment without bill link",
    )
    JournalEntryLine.objects.create(
        journal_entry=manual_je, line_number=1, account=acct_creditors, debit_amount=Decimal("200.00"), credit_amount=Decimal("0.00")
    )
    JournalEntryLine.objects.create(
        journal_entry=manual_je, line_number=2, account=acct_bank, debit_amount=Decimal("0.00"), credit_amount=Decimal("200.00")
    )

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

    assert "Normalized months with multiple PayrollRuns: 1" in text
    assert "normalized_month=2026-10" in text
    assert "Duplicate (payroll_run, employee) slip groups: 1" in text
    assert f"payroll_run_id={run_oct_short.id} employee_id={emp_linked.id} count=2" in text
    assert "Active Users with no linked Employee: 1" in text
    assert f"id={orphan_user.id} email=unlinked@zamirzac.com" in text
    assert "staff_ok@zamirzac.com" not in text

    assert "Overpaid SalesInvoices: 1" in text
    assert "code=INV-AUD-OVER" in text
    assert "Invoices where received_amount != cleared CustomerPayment sum: 1" in text
    assert "Quotations converted more than once: 1" in text
    assert "code=QT-AUD-DUP" in text
    assert "GL-eligible SalesInvoices missing JournalEntry: 1" in text
    assert "PurchaseBills with paid/balance/payment_status mismatch: 1" in text
    assert "code=BILL-PAY-MISMATCH" in text
    assert "SalesInvoices with received_amount > 0 missing cleared payment or GL receipt: 1" in text
    assert "PurchaseBills with paid_amount > 0 missing payment GL (debit 2110): 1" in text
    assert "Manual Debit 2110 / Credit bank-or-cash entries not linked to any bill: 1" in text
    assert "entry_number=JE-MAN-SUP-1" in text

    # Strictly read-only: no GL or stock rows created for bill_missing
    assert JournalEntry.objects.count() == 2
    assert StockMovement.objects.count() == 1
