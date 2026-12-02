"""
Tests for Purchase Order & Supplier Bill Remittance Email Notifications.
Validates email templates, multi-part HTML/plain text, test recipient inclusion,
audit logging, and DRF endpoint integration.
"""

from decimal import Decimal
import pytest
from django.core import mail
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import AuditLog, Branch, Role, User
from apps.parties.models import Supplier, SupplierBankAccount
from apps.purchases.models import PurchaseBill, PurchaseOrder, PurchaseOrderLine
from apps.purchases.services.email_notifications import (
    send_bill_remittance_advice_email,
    send_purchase_order_email,
)


@pytest.mark.django_db
def test_send_purchase_order_email_success(settings):
    settings.TEST_EMAIL_RECIPIENT = "test-recipient@example.com"
    branch = Branch.objects.create(name="Kalamassery Warehouse", code="KLM")
    uom = UnitOfMeasure.objects.create(code="NOS", name="Nos")
    cat = Category.objects.create(name="Raw Materials", slug="raw-materials")
    item = Item.objects.create(name="PVC Sheet 0.76mm", code="RM-PVC", uom=uom, category=cat, purchase_price=Decimal("150.00"))

    supplier = Supplier.objects.create(
        name="Kerala Cards & Foils",
        code="SUP-KCF",
        email="orders@keralacards.com",
        contact_person="Ramesh Babu",
        gstin="32AABCK9988C1Z5",
    )

    po = PurchaseOrder.objects.create(
        code="PO-9001",
        supplier=supplier,
        branch=branch,
        order_date="2026-10-14",
        status="Draft",
    )
    line = PurchaseOrderLine(
        order=po,
        item=item,
        quantity=Decimal("100"),
        unit_price=Decimal("150.00"),
        discount_percentage=Decimal("0.00"),
        tax_rate=Decimal("18.00"),
    )
    line.compute_amounts("32", "32")
    line.save()
    po.recalculate_totals()
    po.save()

    res = send_purchase_order_email(po)
    assert res["success"] is True
    assert po.code in res["message"]
    assert "orders@keralacards.com" in res["dispatched_to"]
    assert "test-recipient@example.com" in res["dispatched_to"]

    # Verify mailbox
    assert len(mail.outbox) == 1
    sent_email = mail.outbox[0]
    assert "Purchase Order PO-9001" in sent_email.subject
    assert "Kerala Cards & Foils" in sent_email.body
    assert "PVC Sheet 0.76mm" in sent_email.body

    # Status must update from Draft to Sent
    po.refresh_from_db()
    assert po.status == "Sent"

    # Audit log entry must exist
    audit = AuditLog.objects.filter(action="PURCHASE_ORDER_SENT", record=po.code).first()
    assert audit is not None
    assert po.code in audit.description


@pytest.mark.django_db
def test_send_purchase_order_email_no_supplier_email():
    supplier = Supplier.objects.create(
        name="No Email Vendor",
        code="SUP-NOEM",
        email="",
    )
    po = PurchaseOrder.objects.create(
        code="PO-9002",
        supplier=supplier,
        order_date="2026-10-14",
    )
    res = send_purchase_order_email(po)
    assert res["success"] is False
    assert res["error"] == "SUPPLIER_NO_EMAIL"
    assert len(mail.outbox) == 0


@pytest.mark.django_db
def test_send_bill_remittance_advice_email_success(settings):
    settings.TEST_EMAIL_RECIPIENT = "test-recipient@example.com"
    supplier = Supplier.objects.create(
        name="Smart Ribbon Tech",
        code="SUP-SRT",
        email="billing@smartribbon.com",
    )
    SupplierBankAccount.objects.create(
        supplier=supplier,
        beneficiary_name="Smart Ribbon Technologies LLP",
        bank_name="HDFC Bank",
        branch_name="MG Road Kochi",
        account_number="50200012345678",
        ifsc_code="HDFC0000123",
        account_type="Current",
        verification_status="Verified",
        is_primary=True,
    )

    bill = PurchaseBill.objects.create(
        code="BILL-5001",
        supplier_bill_no="INV/SRT/8821",
        supplier=supplier,
        bill_date="2026-10-10",
        total_amount=Decimal("45000.00"),
        paid_amount=Decimal("45000.00"),
        balance_amount=Decimal("0.00"),
        payment_status="Paid",
    )

    payment_info = {
        "amount": "45000.00",
        "mode": "NEFT",
        "ref": "UTR-KKBK-9921004",
        "account": "Operating Account",
    }
    res = send_bill_remittance_advice_email(bill, payment_details=payment_info)
    assert res["success"] is True
    assert "billing@smartribbon.com" in res["dispatched_to"]
    assert "test-recipient@example.com" in res["dispatched_to"]

    assert len(mail.outbox) == 1
    sent_email = mail.outbox[0]
    assert "Payment Remittance Advice for BILL-5001" in sent_email.subject
    assert "Smart Ribbon Tech" in sent_email.body
    assert "UTR-KKBK-9921004" in sent_email.body
    assert "XXXXXX5678" in sent_email.body

    audit = AuditLog.objects.filter(action="REMITTANCE_ADVICE_SENT", record=bill.code).first()
    assert audit is not None
    assert bill.code in audit.description


@pytest.mark.django_db
def test_api_send_po_endpoint():
    role = Role.objects.create(
        name="Procurement Head",
        matrix={"Purchase": {"View": True, "Create": True, "Edit": True, "Delete": True}},
    )
    user = User.objects.create_user(
        email="po_manager@zamirzac.com",
        name="PO Officer",
        password="PassWord123!",
        role=role,
    )
    supplier = Supplier.objects.create(
        name="National Lanyards",
        code="SUP-NL",
        email="sales@nationallanyards.com",
    )
    po = PurchaseOrder.objects.create(
        code="PO-9910",
        supplier=supplier,
        order_date="2026-10-14",
    )

    client = APIClient()
    client.force_authenticate(user=user)

    url = f"/api/v1/purchases/orders/{po.pk}/send-po/"
    resp = client.post(url, {}, format="json")
    assert resp.status_code == status.HTTP_200_OK
    assert resp.data["success"] is True
    assert "sales@nationallanyards.com" in resp.data["dispatched_to"]


@pytest.mark.django_db
def test_api_send_remittance_endpoint():
    role = Role.objects.create(
        name="Finance Head",
        matrix={"Purchase": {"View": True, "Create": True, "Edit": True, "Delete": True}},
    )
    user = User.objects.create_user(
        email="finance_head@zamirzac.com",
        name="Finance Officer",
        password="PassWord123!",
        role=role,
    )
    supplier = Supplier.objects.create(
        name="Zebra Inkjet Supplies",
        code="SUP-ZIS",
        email="accounts@zebraink.in",
    )
    bill = PurchaseBill.objects.create(
        code="BILL-5020",
        supplier=supplier,
        bill_date="2026-10-12",
        total_amount=Decimal("12000.00"),
        paid_amount=Decimal("12000.00"),
        balance_amount=Decimal("0.00"),
        payment_status="Paid",
    )

    client = APIClient()
    client.force_authenticate(user=user)

    url = f"/api/v1/purchases/bills/{bill.pk}/send-remittance/"
    payload = {
        "amount": "12000.00",
        "mode": "RTGS",
        "ref": "HDFC-RTGS-882201",
    }
    resp = client.post(url, payload, format="json")
    assert resp.status_code == status.HTTP_200_OK
    assert resp.data["success"] is True
    assert "accounts@zebraink.in" in resp.data["dispatched_to"]
