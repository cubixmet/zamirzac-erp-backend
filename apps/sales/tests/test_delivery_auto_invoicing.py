"""
Unit and integration tests for Sales Order Delivery-to-Invoice Automation.
Tests:
- Order to Invoice atomic conversion.
- Line items, tax calculation, and financial amounts.
- Stock ledger dispatch (OUT movement).
- GL journal auto-posting.
- Customer email notification dispatch.
- AuditLog recording.
- Concurrency protection & idempotency.
- REST API endpoint POST /api/v1/sales/orders/{id}/convert-to-invoice/.
"""

from decimal import Decimal
import pytest
from django.core import mail
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, StockMovement, UnitOfMeasure, WarehouseStock
from apps.core.models import AuditLog, Branch, Role, User
from apps.finance.models import JournalEntry
from apps.parties.models import Customer
from apps.sales.models import SalesInvoice, SalesOrder, SalesOrderLine
from apps.sales.services.order_fulfillment import convert_sales_order_to_invoice


@pytest.fixture
def order_fulfillment_setup(db):
    """Sets up company branch, user, customer, finished good item, and confirmed order."""
    branch = Branch.objects.create(
        code="BR-DELIV",
        name="Delivery Branch Calicut",
        state="Kerala",
        state_code="32",
        is_active=True,
    )
    role = Role.objects.create(
        name="Sales Officer",
        matrix={"Sales": {"View": True, "Create": True, "Edit": True, "Delete": True}},
    )
    user = User.objects.create(
        email="fulfillment_mgr@zamirzac.com",
        name="Fulfillment Officer",
        role=role,
        branch=branch,
        is_staff=True,
        is_superuser=True,
    )
    user.set_password("Admin@123")
    user.save()

    customer = Customer.objects.create(
        code="CUST-FULFILL-01",
        name="Malabar Public School",
        email="office@malabarschool.edu",
        phone="+91 94470 54321",
        city="Kozhikode",
        state="Kerala",
        state_code="32",
        address="Civil Station, Calicut",
    )

    uom = UnitOfMeasure.objects.create(code="NOS", name="Numbers")
    cat = Category.objects.create(name="School ID", slug="school-id")
    item = Item.objects.create(
        code="ITEM-CARD-01",
        name="Standard Student Smart ID Card",
        item_type="Finished Good",
        category=cat,
        uom=uom,
        selling_price=Decimal("100.00"),
        default_tax_rate=Decimal("18.00"),
    )

    # Initialize warehouse stock
    WarehouseStock.objects.create(
        item=item,
        branch=branch,
        quantity=Decimal("500.0000"),
    )

    order = SalesOrder.objects.create(
        code="SO-2026-TEST",
        customer=customer,
        branch=branch,
        order_date=timezone.localdate(),
        delivery_date=timezone.localdate(),
        status="Confirmed",
        gross_amount=Decimal("20000.00"),
        taxable_amount=Decimal("20000.00"),
        tax_amount=Decimal("3600.00"),
        cgst_amount=Decimal("1800.00"),
        sgst_amount=Decimal("1800.00"),
        total_amount=Decimal("23600.00"),
    )
    SalesOrderLine.objects.create(
        order=order,
        item=item,
        description="Smart ID with RFID chip",
        quantity=Decimal("200.0000"),
        unit_price=Decimal("100.00"),
        discount_percentage=Decimal("0.00"),
        tax_rate=Decimal("18.00"),
        gross_amount=Decimal("20000.00"),
        taxable_amount=Decimal("20000.00"),
        tax_amount=Decimal("3600.00"),
        cgst_amount=Decimal("1800.00"),
        sgst_amount=Decimal("1800.00"),
        line_total=Decimal("23600.00"),
    )

    client = APIClient()
    client.force_authenticate(user=user)

    return {
        "user": user,
        "customer": customer,
        "branch": branch,
        "item": item,
        "order": order,
        "client": client,
    }


@pytest.mark.django_db
def test_convert_sales_order_to_invoice_success(order_fulfillment_setup):
    """Verifies that Sales Order conversion generates invoice, reduces stock, posts GL, and emails customer."""
    mail.outbox.clear()
    order = order_fulfillment_setup["order"]
    item = order_fulfillment_setup["item"]
    branch = order_fulfillment_setup["branch"]
    user = order_fulfillment_setup["user"]

    invoice, created = convert_sales_order_to_invoice(order, request_user=user)

    assert created is True
    assert invoice is not None
    assert invoice.code.startswith("INV-")
    assert invoice.customer == order.customer
    assert invoice.sales_order == order
    assert invoice.total_amount == Decimal("23600.00")
    assert invoice.tax_amount == Decimal("3600.00")
    assert invoice.lines.count() == 1

    # 1. Order status updated
    order.refresh_from_db()
    assert order.status == "Invoiced"

    # 2. Stock dispatch movement recorded in catalog ledger
    movement = StockMovement.objects.filter(
        reference_document=invoice.code,
        movement_type="Sales Dispatch",
        direction="OUT",
    ).first()
    assert movement is not None
    assert movement.quantity == Decimal("200.0000")
    assert movement.item == item

    # Remaining warehouse stock
    stock = WarehouseStock.objects.get(item=item, branch=branch)
    assert stock.quantity == Decimal("300.0000")

    # 3. GL Journal Entry auto-posted
    entry = JournalEntry.objects.filter(
        source_document_type="SalesInvoice",
        source_document_id=invoice.id,
    ).first()
    assert entry is not None
    assert entry.status == "Posted"
    assert entry.is_balanced is True
    assert entry.total_debit == Decimal("23600.00")

    # 4. Email notification sent
    assert len(mail.outbox) == 1
    email = mail.outbox[0]
    assert invoice.code in email.subject
    assert "₹23,600.00" in email.body or "23600.00" in email.body

    # 5. AuditLog recorded
    audit = AuditLog.objects.filter(
        action="ORDER_CONVERTED_TO_INVOICE",
        record=order.code,
    ).first()
    assert audit is not None


@pytest.mark.django_db
def test_convert_sales_order_idempotency(order_fulfillment_setup):
    """Verifies that converting the same order twice returns the existing invoice without duplicates."""
    order = order_fulfillment_setup["order"]
    user = order_fulfillment_setup["user"]

    inv1, created1 = convert_sales_order_to_invoice(order, request_user=user)
    assert created1 is True

    inv2, created2 = convert_sales_order_to_invoice(order, request_user=user)
    assert created2 is False
    assert inv1.id == inv2.id
    assert SalesInvoice.objects.filter(sales_order=order).count() == 1


@pytest.mark.django_db
def test_api_convert_to_invoice_endpoint(order_fulfillment_setup):
    """Tests POST /api/v1/sales/orders/{id}/convert-to-invoice/ endpoint."""
    mail.outbox.clear()
    client = order_fulfillment_setup["client"]
    order = order_fulfillment_setup["order"]

    url = f"/api/v1/sales/orders/{order.id}/convert-to-invoice/"
    response = client.post(url, {}, format="json")

    assert response.status_code == status.HTTP_201_CREATED
    data = response.json()
    assert data["success"] is True
    assert data["created"] is True
    assert data["invoice"]["code"].startswith("INV-")
    assert len(mail.outbox) == 1
