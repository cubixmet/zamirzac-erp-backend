"""
Unit tests for Monthly GSTR-1 & GSTR-3B compilation, CSV generation, and automated email dispatch.
"""

from decimal import Decimal
import pytest
from django.core import mail
from django.utils import timezone
from apps.core.models import Branch, Role, SystemSetting, User
from apps.parties.models import Customer, Supplier
from apps.sales.models import SalesInvoice
from apps.purchases.models import PurchaseBill
from apps.finance.gstr_service import (
    compile_monthly_gst_data,
    dispatch_monthly_gstr_email,
    generate_gstr1_csv,
    generate_gstr3b_csv,
)
from apps.sales.tasks import dispatch_monthly_gstr_return_task


@pytest.fixture
def gst_test_setup(db):
    branch = Branch.objects.create(code="BR-GST", name="GST Branch", state_code="32", is_active=True)
    role = Role.objects.create(
        name="Tax Accountant",
        matrix={"GST": {"View": True, "Create": True, "Edit": True, "Delete": True}, "Settings": {"View": True, "Edit": True}},
    )
    user = User.objects.create(
        email="tax_acc@zamirzac.com",
        name="Tax Accountant",
        role=role,
        branch=branch,
        is_staff=True,
    )
    user.set_password("Admin@123")
    user.save()

    customer = Customer.objects.create(
        code="CUST-GST-01",
        name="Calicut ID Solutions",
        gstin="32AAECM1234F1Z5",
        email="purchase@calicutids.in",
        state_code="32",
    )

    supplier = Supplier.objects.create(
        code="SUP-GST-01",
        name="Kalamassery PVC Suppliers",
        gstin="32AABCP9988Q1ZA",
        email="sales@pvcsupplies.com",
        state_code="32",
    )

    # Use current year/month for testing
    today = timezone.localdate()
    y = today.year
    m = today.month

    # Outward supply (Sales Invoice)
    inv = SalesInvoice.objects.create(
        code="INV-GST-TEST-01",
        customer=customer,
        branch=branch,
        invoice_date=today,
        status="Pending",
        taxable_amount=Decimal("10000.00"),
        cgst_amount=Decimal("900.00"),
        sgst_amount=Decimal("900.00"),
        igst_amount=Decimal("0.00"),
        tax_amount=Decimal("1800.00"),
        total_amount=Decimal("11800.00"),
        balance_amount=Decimal("11800.00"),
    )

    # Inward supply (Purchase Bill)
    bill = PurchaseBill.objects.create(
        code="BILL-GST-TEST-01",
        supplier=supplier,
        supplier_bill_no="SUP-INV-881",
        branch=branch,
        bill_date=today,
        stage="Confirmed",
        taxable_amount=Decimal("6000.00"),
        cgst_amount=Decimal("540.00"),
        sgst_amount=Decimal("540.00"),
        igst_amount=Decimal("0.00"),
        tax_amount=Decimal("1080.00"),
        total_amount=Decimal("7080.00"),
        balance_amount=Decimal("7080.00"),
    )

    return {
        "user": user,
        "inv": inv,
        "bill": bill,
        "year": y,
        "month": m,
    }


@pytest.mark.django_db
def test_compile_monthly_gst_data(gst_test_setup):
    """Verifies that GSTR-1, GSTR-2B, and GSTR-3B tax figures are accurately compiled."""
    y = gst_test_setup["year"]
    m = gst_test_setup["month"]

    data = compile_monthly_gst_data(y, m)
    assert data["outward"]["count"] >= 1
    assert data["outward"]["taxable"] == Decimal("10000.00")
    assert data["outward"]["tax"] == Decimal("1800.00")

    assert data["inward"]["count"] >= 1
    assert data["inward"]["taxable"] == Decimal("6000.00")
    assert data["inward"]["tax"] == Decimal("1080.00")

    # Net payable: 1800 - 1080 = 720
    assert data["net_tax_payable"] == Decimal("720.00")


@pytest.mark.django_db
def test_generate_gstr_csvs(gst_test_setup):
    """Verifies that CSV generation produces expected statutory headers and rows."""
    y = gst_test_setup["year"]
    m = gst_test_setup["month"]
    data = compile_monthly_gst_data(y, m)

    csv1 = generate_gstr1_csv(data["outward"]["rows"])
    assert "Invoice Number" in csv1
    assert "Customer GSTIN" in csv1
    assert "INV-GST-TEST-01" in csv1

    csv3b = generate_gstr3b_csv(data)
    assert "Outward Taxable Supplies" in csv3b
    assert "Input Tax Credit" in csv3b
    assert "720.00" in csv3b


@pytest.mark.django_db
def test_dispatch_monthly_gstr_email(gst_test_setup):
    """Verifies that GSTR email is dispatched with CSV attachments and logged."""
    mail.outbox.clear()
    y = gst_test_setup["year"]
    m = gst_test_setup["month"]

    recipients = ["ca.menon@auditfirm.com", "finance@zamirzac.com"]
    res = dispatch_monthly_gstr_email(
        recipient_emails=recipients,
        year=y,
        month=m,
        request_user=gst_test_setup["user"],
    )

    assert res["success"] is True
    assert len(mail.outbox) == 1

    msg = mail.outbox[0]
    assert "Monthly Statutory GST Filing Data" in msg.subject
    assert msg.to == recipients
    assert len(msg.attachments) == 2  # GSTR1 and GSTR3B CSVs


@pytest.mark.django_db
def test_dispatch_monthly_gstr_task_switch(gst_test_setup):
    """Verifies that the Celery scheduled task respects auto_email_gstr_monthly switch."""
    SystemSetting.objects.update_or_create(
        section="gst",
        defaults={
            "data": {
                "auto_email_gstr_monthly": False,
                "gstr_dispatch_day": "10",
                "gstr_recipient_email": "ca@example.com",
            }
        },
    )

    res = dispatch_monthly_gstr_return_task()
    assert res.get("skipped") is True
    assert res.get("reason") == "auto_email_gstr_monthly is disabled"

    # With force=True, it executes even if switch is false
    mail.outbox.clear()
    res_force = dispatch_monthly_gstr_return_task(force=True)
    assert res_force.get("success") is True
    assert len(mail.outbox) >= 1


def test_gstr1_csv_sanitizes_formulas_and_preserves_negative_numbers():
    from apps.common.utils import sanitize_csv_filename

    csv_text = generate_gstr1_csv([
        {
            "code": "CN-001",
            "party": "=CMD|' /C calc'!A0",
            "gstin": "@SUM(1,2)",
            "date": "2026-10-12",
            "taxable": Decimal("-500.00"),
            "cgst": Decimal("-45.00"),
            "sgst": Decimal("-45.00"),
            "igst": Decimal("0.00"),
            "total_tax": Decimal("-90.00"),
            "total_amount": Decimal("-590.00"),
        }
    ])
    assert "'=CMD|' /C calc'!A0" in csv_text
    assert "'@SUM(1,2)" in csv_text
    # Numeric negative values remain unprefixed
    assert ",-500.00,-45.00,-45.00,0.00,-90.00,-590.00" in csv_text
    assert "'-500.00" not in csv_text
    assert sanitize_csv_filename('pb_../"bad\r\n.csv') == "bad_.csv"


@pytest.mark.django_db
def test_gstr_send_email_endpoint_and_history(gst_test_setup):
    """POST /api/v1/finance/gstr/send-email/ sends Excel attachment & records AuditLog history."""
    from rest_framework.test import APIClient

    client = APIClient()
    user = gst_test_setup["user"]
    client.force_authenticate(user=user)
    mail.outbox.clear()

    # Role without Export permission is rejected cleanly with 403
    denied_res = client.post(
        "/api/v1/finance/gstr/send-email/",
        {
            "year": gst_test_setup["year"],
            "month": gst_test_setup["month"],
            "report_type": "gstr3b",
            "recipients": ["ca@auditfirm.in"],
            "body": "Monthly GST summary attached.",
        },
        format="json",
    )
    assert denied_res.status_code == 403

    # Grant Export permission and retry
    user.role.matrix["GST"]["Export"] = True
    user.role.save(update_fields=["matrix"])

    post_res = client.post(
        "/api/v1/finance/gstr/send-email/",
        {
            "year": gst_test_setup["year"],
            "month": gst_test_setup["month"],
            "report_type": "gstr3b",
            "recipients": ["ca@auditfirm.in"],
            "body": "Monthly GST summary attached.",
        },
        format="json",
    )
    assert post_res.status_code == 200
    assert post_res.json()["success"] is True
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["ca@auditfirm.in"]
    assert any(fname.endswith(".xlsx") for fname, _, _ in mail.outbox[0].attachments)

    hist_res = client.get("/api/v1/finance/gstr/send-email/")
    assert hist_res.status_code == 200
    assert len(hist_res.json()) >= 1
