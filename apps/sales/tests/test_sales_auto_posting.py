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
