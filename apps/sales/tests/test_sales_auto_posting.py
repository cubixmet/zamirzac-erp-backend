"""
Tests for Sales Invoice and Customer Payment General Ledger Auto-Posting.
Validates:
- Confirmed Sales Invoices automatically post balanced JournalEntry vouchers to GL.
- Cleared Customer Payments automatically post receipt vouchers to GL.
- Double-posting protection via idempotency_key.
- Proper debit/credit ledger account assignment (Sundry Debtors 1130, Sales 4100/4110, GST 2120, Bank 1120).
"""

from decimal import Decimal
import pytest
from rest_framework.test import APIClient

from apps.core.models import Branch, Role, User
from apps.finance.models import JournalEntry
from apps.finance.services import post_customer_payment_to_gl, post_sales_invoice_to_gl
from apps.parties.models import Customer
from apps.sales.models import CustomerPayment, SalesInvoice


@pytest.fixture
def sales_posting_setup():
    branch = Branch.objects.create(
        code="KL-HQ",
        name="Calicut HQ",
        branch_type="HQ",
        state="Kerala",
        state_code="32",
        is_active=True,
    )

    role = Role.objects.create(
        name="Sales Officer",
        matrix={
            "Sales": {"View": True, "Create": True, "Edit": True, "Delete": True},
            "Accounting": {"View": True, "Create": True, "Edit": True, "Delete": False},
        },
    )

    user = User.objects.create_user(
        email="sales@zamirzac.com",
        password="Password123!",
        role=role,
        branch=branch,
        name="Sales Officer",
        is_active=True,
    )

    customer = Customer.objects.create(
        code="CUST-001",
        name="Apex Corporation",
        state="Kerala",
        state_code="32",
    )

    client = APIClient()
    client.force_authenticate(user=user)

    return {
        "client": client,
        "user": user,
        "branch": branch,
        "customer": customer,
    }


@pytest.mark.django_db
def test_sales_invoice_auto_posts_to_gl(sales_posting_setup):
    """Creating a confirmed Sales Invoice automatically creates and posts a balanced GL voucher."""
    branch = sales_posting_setup["branch"]
    customer = sales_posting_setup["customer"]
    user = sales_posting_setup["user"]

    invoice = SalesInvoice.objects.create(
        code="INV-2026-001",
        customer=customer,
        branch=branch,
        invoice_date="2026-04-15",
        status="Pending",
        gross_amount=Decimal("10000.00"),
        taxable_amount=Decimal("10000.00"),
        tax_amount=Decimal("1800.00"),
        cgst_amount=Decimal("900.00"),
        sgst_amount=Decimal("900.00"),
        total_amount=Decimal("11800.00"),
        balance_amount=Decimal("11800.00"),
    )

    entry = post_sales_invoice_to_gl(invoice, user=user)

    assert entry is not None
    assert entry.status == "Posted"
    assert entry.source_document_type == "SalesInvoice"
    assert entry.source_document_id == invoice.id
    assert entry.is_balanced is True
    assert entry.total_debit == Decimal("11800.00")
    assert entry.total_credit == Decimal("11800.00")

    # Verify idempotency
    second_entry = post_sales_invoice_to_gl(invoice, user=user)
    assert second_entry.id == entry.id
    assert JournalEntry.objects.filter(source_document_type="SalesInvoice", source_document_id=invoice.id).count() == 1


@pytest.mark.django_db
def test_customer_payment_auto_posts_to_gl(sales_posting_setup):
    """Cleared customer payments automatically generate and post balanced Receipt vouchers."""
    branch = sales_posting_setup["branch"]
    customer = sales_posting_setup["customer"]
    user = sales_posting_setup["user"]

    invoice = SalesInvoice.objects.create(
        code="INV-2026-002",
        customer=customer,
        branch=branch,
        invoice_date="2026-04-16",
        status="Pending",
        total_amount=Decimal("5000.00"),
        taxable_amount=Decimal("5000.00"),
    )

    payment = CustomerPayment.objects.create(
        code="PAY-REC-001",
        customer=customer,
        invoice=invoice,
        payment_date="2026-04-17",
        amount=Decimal("5000.00"),
        payment_mode="UPI",
        reference_number="UPI/123456789",
        status="Cleared",
    )

    entry = post_customer_payment_to_gl(payment, user=user)

    assert entry is not None
    assert entry.status == "Posted"
    assert entry.entry_type == "Receipt"
    assert entry.source_document_type == "CustomerPayment"
    assert entry.source_document_id == payment.id
    assert entry.is_balanced is True
    assert entry.total_debit == Decimal("5000.00")
    assert entry.total_credit == Decimal("5000.00")

    # Check that Bank Account (1120) is debited and Sundry Debtors (1130) is credited
    lines = list(entry.lines.select_related("account").order_by("line_number"))
    assert lines[0].account.code == "1120"
    assert lines[0].debit_amount == Decimal("5000.00")
    assert lines[1].account.code == "1130"
    assert lines[1].credit_amount == Decimal("5000.00")


@pytest.mark.django_db
def test_locked_period_blocks_invoice_and_payment_atomically(sales_posting_setup):
    """If GL posting fails (e.g. locked period), invoice/payment API rolls back cleanly instead of silently skipping GL."""
    import datetime
    from apps.catalog.models import Category, Item, UnitOfMeasure
    from apps.finance.models import AccountingPeriod, FiscalYear

    cat = Category.objects.create(name="Cards Lock", slug="cards-lock")
    uom = UnitOfMeasure.objects.create(code="NosLock", name="Numbers")
    item = Item.objects.create(
        code="ITEM-LOCK-01",
        name="ID Card",
        item_type="Finished Good",
        category=cat,
        uom=uom,
        selling_price=Decimal("1000.00"),
        default_tax_rate=Decimal("18.00"),
    )

    fy = FiscalYear.objects.create(
        code="FY-LOCK-26",
        name="FY 2026-27",
        start_date=datetime.date(2026, 4, 1),
        end_date=datetime.date(2027, 3, 31),
        is_active=True,
    )
    AccountingPeriod.objects.create(
        fiscal_year=fy,
        period_number=1,
        name="Apr 2026",
        start_date=datetime.date(2026, 4, 1),
        end_date=datetime.date(2026, 4, 30),
        is_locked=True,
    )

    client = sales_posting_setup["client"]
    customer = sales_posting_setup["customer"]
    branch = sales_posting_setup["branch"]

    inv_res = client.post(
        "/api/v1/sales/invoices/",
        {
            "customer": customer.id,
            "branch": branch.id,
            "invoice_date": "2026-04-15",
            "status": "Pending",
            "lines": [
                {
                    "item": item.id,
                    "description": "ID Card",
                    "quantity": "10.0000",
                    "unit_price": "1000.00",
                    "tax_rate": "18.00",
                }
            ],
        },
        format="json",
    )
    assert inv_res.status_code == 400
    assert "locked" in str(inv_res.data).lower()
    assert SalesInvoice.objects.filter(customer=customer).count() == 0

    # Unlocked May 2026 succeeds and posts GL
    ok_inv_res = client.post(
        "/api/v1/sales/invoices/",
        {
            "customer": customer.id,
            "branch": branch.id,
            "invoice_date": "2026-05-05",
            "status": "Pending",
            "lines": [
                {
                    "item": item.id,
                    "description": "ID Card",
                    "quantity": "10.0000",
                    "unit_price": "1000.00",
                    "tax_rate": "18.00",
                }
            ],
        },
        format="json",
    )
    assert ok_inv_res.status_code == 201, ok_inv_res.data
    ok_inv = SalesInvoice.objects.get(pk=ok_inv_res.json()["id"])

    # Paying in locked Apr 2026 rolls back atomically with 400 instead of silently skipping GL
    pay_res = client.post(
        "/api/v1/sales/payments/",
        {
            "customer": customer.id,
            "invoice": ok_inv.id,
            "payment_date": "2026-04-20",
            "amount": "5000.00",
            "payment_mode": "NEFT",
            "status": "Cleared",
        },
        format="json",
    )
    assert pay_res.status_code == 400
    assert "locked" in str(pay_res.data).lower()
    assert CustomerPayment.objects.filter(invoice=ok_inv).count() == 0
    ok_inv.refresh_from_db()
    assert ok_inv.received_amount == Decimal("0.00")
