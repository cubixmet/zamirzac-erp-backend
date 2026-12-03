"""Tests for real server-side CSV, Excel (.xlsx), and PDF downloads across ERP modules."""

import io
from decimal import Decimal

import pytest
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Branch, Role, User
from apps.parties.models import Customer, Supplier
from apps.purchases.models import PurchaseBill, PurchaseBillLine, PurchaseOrder, PurchaseOrderLine
from apps.sales.models import (
    CustomerPayment,
    Quotation,
    QuotationLine,
    SalesInvoice,
    SalesInvoiceLine,
)


@pytest.mark.django_db
class TestExportsAndPdfs:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.client = APIClient()
        self.full_role = Role.objects.create(
            name="Export Admin",
            matrix={
                mod: {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True, "Export": True}
                for mod in [
                    "Sales",
                    "Quotations",
                    "CRM",
                    "Purchase",
                    "Inventory",
                    "Manufacturing",
                    "Accounting",
                    "GST",
                    "Employees",
                    "Payroll",
                    "Reports",
                    "Settings",
                    "Documents",
                ]
            },
        )
        self.no_export_role = Role.objects.create(
            name="Viewer Without Export",
            matrix={
                mod: {"View": True, "Create": False, "Edit": False, "Delete": False, "Approve": False, "Export": False}
                for mod in ["Sales", "GST", "Reports", "Accounting", "Purchase"]
            },
        )
        self.admin = User.objects.create_superuser(
            email="export-admin@example.com",
            name="Export Admin",
            password="StrongPassword99!",
            role=self.full_role,
        )
        self.viewer = User.objects.create_user(
            email="export-viewer@example.com",
            name="Viewer User",
            password="StrongPassword99!",
            role=self.no_export_role,
        )
        self.branch = Branch.objects.create(code="EXP-HQ", name="Export Branch", state="Kerala", state_code="32")
        self.cat = Category.objects.create(name="Cards Export Test")
        self.uom = UnitOfMeasure.objects.create(name="Piece", code="Nos")
        self.item = Item.objects.create(
            code="ITM-EXP-1",
            name="Smart PVC Card",
            item_type="Finished Good",
            category=self.cat,
            uom=self.uom,
            purchase_price=Decimal("40.00"),
            selling_price=Decimal("100.00"),
            default_tax_rate=Decimal("18.00"),
        )
        self.customer = Customer.objects.create(
            code="CUS-EXP-1",
            name="St. Xavier Export School",
            customer_type="School",
            state="Kerala",
            state_code="32",
            gstin="32AABCS1429B1ZS",
        )
        self.supplier = Supplier.objects.create(
            code="SUP-EXP-1",
            name="Kerala Plastics Supply",
            state="Kerala",
            state_code="32",
            gstin="32AAACK1234F1Z5",
        )

    def test_tabular_export_csv_xlsx_pdf_and_rbac_and_formula_sanitization(self):
        payload = {
            "module": "Reports",
            "format": "csv",
            "title": "Revenue Summary",
            "headers": ["Customer", "Amount"],
            "rows": [["=CMD|'/C calc'!A0", 1500.5], ["Normal School", 2000.0]],
            "totals": ["Total", 3500.5],
            "filename": "revenue_summary",
        }
        # Viewer lacking Reports.Export is denied
        self.client.force_authenticate(user=self.viewer)
        r_denied = self.client.post("/api/v1/exports/tabular/", payload, format="json")
        assert r_denied.status_code == status.HTTP_403_FORBIDDEN

        # Admin succeeds in CSV, XLSX, and PDF
        self.client.force_authenticate(user=self.admin)
        r_csv = self.client.post("/api/v1/exports/tabular/", payload, format="json")
        assert r_csv.status_code == status.HTTP_200_OK
        assert "text/csv" in r_csv["Content-Type"]
        text = r_csv.content.decode("utf-8-sig")
        assert "'=CMD" in text

        r_xlsx = self.client.post("/api/v1/exports/tabular/", {**payload, "format": "xlsx"}, format="json")
        assert r_xlsx.status_code == status.HTTP_200_OK
        assert "spreadsheetml.sheet" in r_xlsx["Content-Type"]
        wb = load_workbook(io.BytesIO(r_xlsx.content))
        ws = wb.active
        values = [[cell.value for cell in row] for row in ws.iter_rows()]
        flat = [v for row in values for v in row if v is not None]
        assert "'=CMD|'/C calc'!A0" in flat
        assert 3500.5 in flat

        r_pdf = self.client.post("/api/v1/exports/tabular/", {**payload, "format": "pdf"}, format="json")
        assert r_pdf.status_code == status.HTTP_200_OK
        assert r_pdf["Content-Type"] == "application/pdf"
        assert r_pdf.content.startswith(b"%PDF-")

    def test_sales_exports_and_voucher_pdfs_respect_non_gst_and_rbac(self):
        today = timezone.localdate()
        inv_gst = SalesInvoice.objects.create(
            code="INV-EXP-100",
            customer=self.customer,
            branch=self.branch,
            invoice_date=today,
            status="Pending",
            taxable_amount=Decimal("100.00"),
            cgst_amount=Decimal("9.00"),
            sgst_amount=Decimal("9.00"),
            tax_amount=Decimal("18.00"),
            total_amount=Decimal("118.00"),
            balance_amount=Decimal("118.00"),
            is_non_gst=False,
        )
        SalesInvoiceLine.objects.create(
            invoice=inv_gst,
            item=self.item,
            description="Smart PVC Card",
            quantity=Decimal("1.00"),
            unit_price=Decimal("100.00"),
            tax_rate=Decimal("18.00"),
            cgst_amount=Decimal("9.00"),
            sgst_amount=Decimal("9.00"),
            taxable_amount=Decimal("100.00"),
            line_total=Decimal("118.00"),
        )
        SalesInvoice.objects.create(
            code="INV-NONGST-999",
            customer=self.customer,
            branch=self.branch,
            invoice_date=today,
            status="Pending",
            taxable_amount=Decimal("500.00"),
            total_amount=Decimal("500.00"),
            balance_amount=Decimal("500.00"),
            is_non_gst=True,
        )
        quot = Quotation.objects.create(
            code="QTN-EXP-100",
            customer=self.customer,
            branch=self.branch,
            quotation_date=today,
            status="Sent",
            taxable_amount=Decimal("100.00"),
            total_amount=Decimal("118.00"),
        )
        QuotationLine.objects.create(
            quotation=quot, item=self.item, description="Card", quantity=Decimal("1.00"), unit_price=Decimal("100.00"), line_total=Decimal("118.00")
        )
        pay = CustomerPayment.objects.create(
            code="RCP-EXP-100",
            customer=self.customer,
            invoice=inv_gst,
            amount=Decimal("50.00"),
            payment_date=today,
            payment_mode="UPI",
            status="Cleared",
        )

        # Viewer without Export gets 403 on list export
        self.client.force_authenticate(user=self.viewer)
        assert self.client.get("/api/v1/sales/invoices/export/?format=csv").status_code == status.HTTP_403_FORBIDDEN

        self.client.force_authenticate(user=self.admin)
        r_list_csv = self.client.get("/api/v1/sales/invoices/export/?format=csv")
        assert r_list_csv.status_code == status.HTTP_200_OK
        csv_body = r_list_csv.content.decode("utf-8-sig")
        assert "INV-EXP-100" in csv_body
        assert "INV-NONGST-999" not in csv_body  # Non-GST strictly isolated

        for url in (
            f"/api/v1/sales/invoices/{inv_gst.id}/pdf/",
            f"/api/v1/sales/quotations/{quot.id}/pdf/",
            f"/api/v1/sales/payments/{pay.id}/pdf/",
            f"/api/v1/parties/customers/{self.customer.id}/statement-pdf/",
        ):
            res = self.client.get(url)
            assert res.status_code == status.HTTP_200_OK, url
            assert res["Content-Type"] == "application/pdf"
            assert res.content.startswith(b"%PDF-")

    def test_purchase_and_gst_exports_and_pdfs(self):
        today = timezone.localdate()
        po = PurchaseOrder.objects.create(
            code="PO-EXP-100",
            supplier=self.supplier,
            branch=self.branch,
            order_date=today,
            status="Sent",
            taxable_amount=Decimal("400.00"),
            tax_amount=Decimal("72.00"),
            total_amount=Decimal("472.00"),
        )
        PurchaseOrderLine.objects.create(
            order=po, item=self.item, quantity=Decimal("10.00"), unit_price=Decimal("40.00"), line_total=Decimal("472.00")
        )
        bill = PurchaseBill.objects.create(
            code="PB-EXP-100",
            supplier_bill_no="SUP-99",
            supplier=self.supplier,
            purchase_order=po,
            branch=self.branch,
            bill_date=today,
            stage="Posted",
            taxable_amount=Decimal("400.00"),
            cgst_amount=Decimal("36.00"),
            sgst_amount=Decimal("36.00"),
            tax_amount=Decimal("72.00"),
            total_amount=Decimal("472.00"),
            balance_amount=Decimal("472.00"),
        )
        PurchaseBillLine.objects.create(
            bill=bill, item=self.item, quantity=Decimal("10.00"), unit_price=Decimal("40.00"), line_total=Decimal("472.00")
        )
        SalesInvoice.objects.create(
            code="INV-GST-REP-1",
            customer=self.customer,
            branch=self.branch,
            invoice_date=today,
            status="Pending",
            taxable_amount=Decimal("1000.00"),
            cgst_amount=Decimal("90.00"),
            sgst_amount=Decimal("90.00"),
            tax_amount=Decimal("180.00"),
            total_amount=Decimal("1180.00"),
            balance_amount=Decimal("1180.00"),
            is_non_gst=False,
        )

        self.client.force_authenticate(user=self.admin)
        for url in (
            f"/api/v1/purchases/orders/{po.id}/pdf/",
            f"/api/v1/purchases/bills/{bill.id}/pdf/",
        ):
            r = self.client.get(url)
            assert r.status_code == status.HTTP_200_OK
            assert r.content.startswith(b"%PDF-")

        r_bills_xlsx = self.client.get("/api/v1/purchases/bills/export/?format=xlsx")
        assert r_bills_xlsx.status_code == status.HTTP_200_OK
        wb = load_workbook(io.BytesIO(r_bills_xlsx.content))
        assert wb.active.max_row >= 2

        for gtype in ("gstr1", "gstr2", "gstr3b", "hsn"):
            for fmt in ("csv", "xlsx", "pdf"):
                r_gst = self.client.get(
                    f"/api/v1/finance/gstr/export/?type={gtype}&year={today.year}&month={today.month}&format={fmt}"
                )
                assert r_gst.status_code == status.HTTP_200_OK, f"{gtype}/{fmt}"

    def test_all_remaining_module_exports_and_payslip_and_je_pdfs(self):
        from apps.finance.models import Account, JournalEntry, JournalEntryLine
        from apps.finance.services import get_or_create_financial_period
        from apps.hr.models import Department, Employee, PayrollSlip

        today = timezone.localdate()
        fy, period = get_or_create_financial_period(today, self.branch)
        dept = Department.objects.create(name="Production Exp")
        emp = Employee.objects.create(
            code="EMP-EXP-1",
            name="Export Staff",
            department=dept,
            account_number="12345678901234",
            gross_salary=Decimal("30000.00"),
        )
        slip = PayrollSlip.objects.create(
            code="SLIP-EXP-1",
            employee=emp,
            month="October 2026",
            basic=Decimal("18000.00"),
            hra=Decimal("7200.00"),
            pf=Decimal("1800.00"),
            gross=Decimal("30000.00"),
            deductions=Decimal("1800.00"),
            net=Decimal("28200.00"),
        )
        acct = Account.objects.create(code="9100", name="Test Bank", account_type="Assets")
        je = JournalEntry.objects.create(
            entry_number="JV-EXP-1",
            entry_type="Manual",
            date=today,
            fiscal_year=fy,
            accounting_period=period,
            status="Draft",
            narration="Test voucher",
        )
        JournalEntryLine.objects.create(journal_entry=je, line_number=1, account=acct, debit_amount=Decimal("100.00"))
        JournalEntryLine.objects.create(journal_entry=je, line_number=2, account=acct, credit_amount=Decimal("100.00"))

        self.client.force_authenticate(user=self.admin)
        for url in (
            "/api/v1/sales/orders/export/?format=csv",
            "/api/v1/sales/returns/export/?format=csv",
            "/api/v1/sales/payments/export/?format=csv",
            "/api/v1/sales/credit-notes/export/?format=csv",
            "/api/v1/purchases/orders/export/?format=csv",
            "/api/v1/purchases/returns/export/?format=csv",
            "/api/v1/finance/accounts/export/?format=xlsx",
            "/api/v1/finance/journal-entries/export/?format=csv",
            "/api/v1/catalog/items/export/?format=xlsx",
            "/api/v1/catalog/movements/export/?format=csv",
            "/api/v1/manufacturing/orders/export/?format=csv",
            "/api/v1/parties/customers/export/?format=csv",
            "/api/v1/parties/suppliers/export/?format=csv",
            "/api/v1/hr/employees/export/?format=csv",
            "/api/v1/hr/attendance/export/?format=csv",
            "/api/v1/hr/payroll-slips/export/?format=xlsx",
            "/api/v1/hr/travel-claims/export/?format=csv",
            "/api/v1/activity/export/?format=csv",
        ):
            r = self.client.get(url)
            assert r.status_code == status.HTTP_200_OK, url

        # Employee export must never leak full bank account number
        emp_csv = self.client.get("/api/v1/hr/employees/export/?format=csv").content.decode("utf-8-sig")
        assert "12345678901234" not in emp_csv

        for pdf_url in (
            f"/api/v1/hr/payroll-slips/{slip.id}/pdf/",
            f"/api/v1/finance/journal-entries/{je.id}/pdf/",
        ):
            rp = self.client.get(pdf_url)
            assert rp.status_code == status.HTTP_200_OK, pdf_url
            assert rp.content.startswith(b"%PDF-")
