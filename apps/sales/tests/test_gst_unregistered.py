"""A business without a GSTIN (GST_REGISTERED=False) must never charge or claim GST."""

from decimal import Decimal

import pytest
from django.core import mail
from django.utils import timezone
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.common import exports
from apps.core.models import Branch, Company, SystemSetting, User
from apps.finance.gstr_service import dispatch_monthly_gstr_email
from apps.finance.models import JournalEntry
from apps.finance.services import post_purchase_bill_to_gl, post_sales_invoice_to_gl
from apps.parties.models import Customer, Supplier
from apps.purchases.models import PurchaseBill, PurchaseBillLine
from apps.sales.models import SalesInvoice
from apps.sales.services.email_notifications import send_sales_invoice_email

GSTIN = "32AXDPN2087L1ZB"


@pytest.fixture
def biz(db):
    Company.objects.create(pk=1, name="Csc", gstin=GSTIN, state_code="32")
    branch = Branch.objects.create(code="HQ", name="HQ", state_code="32")
    user = User.objects.create_superuser(email="boss@example.com", password="Test-Pass-123", name="Boss")
    uom = UnitOfMeasure.objects.create(code="NOS", name="Numbers")
    cat = Category.objects.create(name="Cards", slug="cards")
    item = Item.objects.create(
        code="C1", name="Card", category=cat, uom=uom, selling_price=Decimal("100"), default_tax_rate=Decimal("18")
    )
    customer = Customer.objects.create(code="CU1", name="Buyer", email="buyer@example.com", state_code="32")
    supplier = Supplier.objects.create(code="SU1", name="Vendor", state_code="32")
    client = APIClient()
    client.force_authenticate(user)
    return {"branch": branch, "item": item, "customer": customer, "supplier": supplier, "client": client}


def create_invoice(biz, tax_rate="18.00"):
    today = timezone.localdate()
    res = biz["client"].post(
        "/api/v1/sales/invoices/",
        {
            "customer": biz["customer"].id,
            "branch": biz["branch"].id,
            "invoice_date": str(today),
            "due_date": str(today),
            "lines": [{"item": biz["item"].id, "quantity": "2", "unit_price": "100.00", "tax_rate": tax_rate}],
        },
        format="json",
    )
    assert res.status_code == 201, res.content
    return SalesInvoice.objects.get(code=res.json().get("code") or res.json()["data"]["code"])


def pdf_text(monkeypatch, render):
    """Collect every paragraph the PDF builder writes."""
    seen = []
    real = exports.Paragraph
    monkeypatch.setattr(exports, "Paragraph", lambda text, *a, **k: seen.append(str(text)) or real(text, *a, **k))
    assert render().status_code == 200
    return " | ".join(seen).lower()


def test_unregistered_sale_has_no_gst_anywhere(biz, settings, monkeypatch):
    settings.GST_REGISTERED = False
    inv = create_invoice(biz)

    assert (inv.taxable_amount, inv.tax_amount, inv.total_amount) == (Decimal("200"), Decimal("0"), Decimal("200"))
    assert inv.lines.get().tax_rate == Decimal("0")
    assert inv.is_non_gst is False  # stays in normal lists and in the accounts
    assert inv.code.startswith("INV")
    assert len(inv.code) <= 16  # GST limit for an invoice number

    entry = post_sales_invoice_to_gl(inv)
    assert not entry.lines.filter(account__code="2120").exists()
    assert entry.total_debit == entry.total_credit == Decimal("200.00")

    url = f"/api/v1/sales/invoices/{inv.id}/pdf/"
    text = pdf_text(monkeypatch, lambda: biz["client"].get(url))
    for word in ("tax invoice", "gst", "tax %", "tax type", "taxable"):
        assert word not in text, word

    mail.outbox.clear()
    assert send_sales_invoice_email(inv)["success"]
    msg = mail.outbox[-1]
    body = msg.subject + msg.body + msg.alternatives[0][0]
    assert msg.subject.startswith("Invoice ")
    for word in ("tax invoice", "gst", "taxable"):
        assert word not in body.lower(), word


def test_registered_sale_is_unchanged(biz, monkeypatch):
    inv = create_invoice(biz)
    assert (inv.tax_amount, inv.total_amount) == (Decimal("36"), Decimal("236"))
    url = f"/api/v1/sales/invoices/{inv.id}/pdf/"
    text = pdf_text(monkeypatch, lambda: biz["client"].get(url))
    assert "tax invoice" in text and GSTIN.lower() in text and "cgst" in text
    mail.outbox.clear()
    send_sales_invoice_email(inv)
    html = mail.outbox[-1].alternatives[0][0]
    assert "TAX INVOICE" in html and GSTIN in html and "Total Tax (GST)" in html


def make_bill(biz):
    today = timezone.localdate()
    bill = PurchaseBill.objects.create(
        code="PB-1", supplier=biz["supplier"], branch=biz["branch"], bill_date=today, due_date=today,
        taxable_amount=Decimal("100"), tax_amount=Decimal("18"), cgst_amount=Decimal("9"),
        sgst_amount=Decimal("9"), total_amount=Decimal("118"), stage="Posted",
    )
    line = PurchaseBillLine(
        bill=bill, item=biz["item"], quantity=Decimal("1"), unit_price=Decimal("100"), tax_rate=Decimal("18")
    )
    line.compute_amounts("32", "32")
    line.save()
    return bill


@pytest.mark.parametrize("registered,cost,input_tax", [(False, "118.00", None), (True, "100.00", "18.00")])
def test_purchase_gst_is_cost_only_when_unregistered(biz, settings, registered, cost, input_tax):
    settings.GST_REGISTERED = registered
    bill = make_bill(biz)
    JournalEntry.objects.filter(source_document_type="PurchaseBill").delete()
    entry = post_purchase_bill_to_gl(bill)
    assert bill.lines.get().tax_amount == Decimal("18.00")  # what the supplier charged is kept
    assert sum(x.debit_amount for x in entry.lines.filter(account__code="5100")) == Decimal(cost)
    tax = sum(x.debit_amount for x in entry.lines.filter(account__code="1150"))
    assert tax == Decimal(input_tax or "0")
    assert entry.total_debit == entry.total_credit == Decimal("118.00")


def test_gst_returns_are_never_sent_when_unregistered(biz, settings):
    settings.GST_REGISTERED = False
    mail.outbox.clear()
    assert dispatch_monthly_gstr_email(recipient_emails=["ca@example.com"])["error"] == "NOT_GST_REGISTERED"
    assert not mail.outbox


def test_gst_returns_have_no_fallback_recipient(biz):
    SystemSetting.objects.filter(section="gst").delete()
    mail.outbox.clear()
    assert dispatch_monthly_gstr_email()["error"] == "NO_RECIPIENTS"
    assert not mail.outbox


def test_user_without_password_gets_no_known_password(biz):
    from apps.core.serializers import UserCreateSerializer

    s = UserCreateSerializer(data={"email": "new@example.com", "name": "New", "status": "Active"})
    assert s.is_valid(), s.errors
    assert not s.save().has_usable_password()


LAYOUTS = ["Tally Theme", "Landscape Theme 1", "Landscape Theme 2", "GST Theme 1", "Header Banner Theme"]


@pytest.mark.parametrize("layout,paper", [(x, "A4") for x in LAYOUTS] + [("Tally Theme", "THERMAL")])
def test_every_print_theme_hides_gst_when_unregistered(biz, settings, monkeypatch, layout, paper):
    settings.GST_REGISTERED = False
    SystemSetting.objects.update_or_create(section="print", defaults={"data": {"regular_layout": layout}})
    inv = create_invoice(biz)
    url = f"/api/v1/sales/invoices/{inv.id}/pdf/?paper={paper}"
    text = pdf_text(monkeypatch, lambda: biz["client"].get(url))
    assert "invoice" in text and "200.00" in text
    for word in ("tax invoice", "gst", "tax %", "tax type", "taxable"):
        assert word not in text, word
