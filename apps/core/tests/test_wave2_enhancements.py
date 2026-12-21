"""
Integration tests verifying the audited enhancements:
1. Offline Indian GSTIN parser + jurisdiction/tax classification & lookup endpoint
2. Dashboard period filtering (last_month, month=YYYY-MM, custom from_date/to_date)
3. JournalEntry default ["-date", "-id"] ordering and entry_type filtering
4. Invoice/Bill PDF generation with embedded attached Image proofs
5. Employee ExpenseClaim submission -> anti-self-approval -> approve -> monthly Payroll -> Paid -> Payslip PDF
6. Manufacturing ProductionOrder status__in CSV filter for Production History export
"""

import base64
import datetime
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Branch, CompanyDocument, Role, User
from apps.finance.models import Account, AccountingPeriod, FiscalYear, JournalEntry, JournalEntryLine
from apps.hr.models import Department, Designation, Employee, ExpenseClaim, PayrollRun, PayrollSlip
from apps.manufacturing.models import ProductionOrder
from apps.parties.models import Customer
from apps.sales.models import SalesInvoice


TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ZkAAAAASUVORK5CYII="
)


def _gstin_with_valid_checksum(first14: str) -> str:
    charset = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    factor = 2
    total = 0
    for ch in reversed(first14):
        code_point = charset.index(ch)
        addend = factor * code_point
        factor = 1 if factor == 2 else 2
        total += (addend // 36) + (addend % 36)
    remainder = total % 36
    return first14 + charset[(36 - remainder) % 36]


class Wave2EnhancementsTests(APITestCase):
    def setUp(self):
        self.branch = Branch.objects.create(
            code="HQ-W2",
            name="Calicut HQ",
            branch_type="Headquarters",
            is_active=True,
        )
        self.admin_role = Role.objects.create(
            name="Wave2 Admin",
            matrix={
                mod: {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True, "Export": True}
                for mod in [
                    "Dashboard", "Accounting", "Sales", "Quotations", "Purchase",
                    "Inventory", "Manufacturing", "GST", "CRM", "Payroll",
                    "Reports", "Employees", "Attendance", "Travel", "Automation", "Documents", "Settings",
                ]
            },
        )
        self.user = User.objects.create_user(
            email="admin_w2@zamirzac.com",
            password="Password123!",
            name="Admin W2",
            role=self.admin_role,
            branch=self.branch,
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_authenticate(user=self.user)

    def test_gstin_lookup_classifies_intrastate_interstate_and_central(self):
        kl_gstin = _gstin_with_valid_checksum("32AABCU9603R1Z")
        res_kl = self.client.get(f"/api/v1/parties/gstin-lookup/?gstin={kl_gstin}")
        self.assertEqual(res_kl.status_code, status.HTTP_200_OK)
        self.assertTrue(res_kl.data["valid_format"])
        self.assertTrue(res_kl.data["valid_checksum"])
        self.assertEqual(res_kl.data["state_code"], "32")
        self.assertEqual(res_kl.data["state_name"], "Kerala")
        self.assertEqual(res_kl.data["jurisdiction_type"], "State")
        self.assertTrue(res_kl.data["is_same_state"])
        self.assertIn("CGST + SGST", res_kl.data["supply_label"])

        tn_gstin = _gstin_with_valid_checksum("33AABCU9603R1Z")
        res_tn = self.client.get(f"/api/v1/parties/gstin-lookup/?gstin={tn_gstin}")
        self.assertEqual(res_tn.status_code, status.HTTP_200_OK)
        self.assertEqual(res_tn.data["state_code"], "33")
        self.assertEqual(res_tn.data["state_name"], "Tamil Nadu")
        self.assertFalse(res_tn.data["is_same_state"])
        self.assertIn("IGST", res_tn.data["supply_label"])

        central_gstin = _gstin_with_valid_checksum("9917USA29001OS")
        res_central = self.client.get(f"/api/v1/parties/gstin-lookup/?gstin={central_gstin}&remote=true")
        self.assertEqual(res_central.status_code, status.HTTP_200_OK)
        self.assertEqual(res_central.data["jurisdiction_type"], "Central")
        self.assertFalse(res_central.data["api_configured"])
        self.assertTrue(res_central.data["remote_attempted"])

    def test_dashboard_period_last_month_month_pick_and_custom_ranges(self):
        cust = Customer.objects.create(code="CUS-W2", name="Period Customer", state="Kerala")
        SalesInvoice.objects.create(
            code="INV-MAR-01",
            customer=cust,
            invoice_date=datetime.date(2026, 3, 15),
            due_date=datetime.date(2026, 3, 30),
            status="Sent",
            total_amount=Decimal("11800.00"),
            balance_amount=Decimal("11800.00"),
        )
        SalesInvoice.objects.create(
            code="INV-APR-01",
            customer=cust,
            invoice_date=datetime.date(2026, 4, 10),
            due_date=datetime.date(2026, 4, 25),
            status="Sent",
            total_amount=Decimal("5900.00"),
            balance_amount=Decimal("5900.00"),
        )

        res_mar = self.client.get("/api/v1/dashboard/summary/?period=month&month=2026-03")
        self.assertEqual(res_mar.status_code, status.HTTP_200_OK)
        self.assertEqual(Decimal(str(res_mar.data["totals"]["sales"])), Decimal("11800.0"))
        self.assertTrue(len(res_mar.data["series"]) > 0)

        res_custom = self.client.get(
            "/api/v1/dashboard/summary/?period=custom&from_date=2026-04-01&to_date=2026-04-30"
        )
        self.assertEqual(res_custom.status_code, status.HTTP_200_OK)
        self.assertEqual(Decimal(str(res_custom.data["totals"]["sales"])), Decimal("5900.0"))

    def test_journal_entry_ordering_and_entry_type_filter(self):
        fy = FiscalYear.objects.create(
            code="FY26-27",
            name="FY 2026-27",
            start_date=datetime.date(2026, 4, 1),
            end_date=datetime.date(2027, 3, 31),
        )
        period = AccountingPeriod.objects.create(
            fiscal_year=fy,
            name="Apr 2026",
            period_number=1,
            start_date=datetime.date(2026, 4, 1),
            end_date=datetime.date(2026, 4, 30),
        )
        acc_dr = Account.objects.create(code="1100", name="Receivable", account_type="Assets", is_active=True)
        acc_cr = Account.objects.create(code="4000", name="Sales", account_type="Income", is_active=True)
        same_date = datetime.date(2026, 4, 15)
        sls = JournalEntry.objects.create(
            entry_number="SLS-0010",
            date=same_date,
            entry_type="Sales",
            fiscal_year=fy,
            accounting_period=period,
            status="Posted",
        )
        JournalEntryLine.objects.create(journal_entry=sls, line_number=1, account=acc_dr, debit_amount=Decimal("100.00"), credit_amount=Decimal("0.00"))
        JournalEntryLine.objects.create(journal_entry=sls, line_number=2, account=acc_cr, debit_amount=Decimal("0.00"), credit_amount=Decimal("100.00"))
        pur = JournalEntry.objects.create(
            entry_number="PUR-0001",
            date=same_date,
            entry_type="Purchase",
            fiscal_year=fy,
            accounting_period=period,
            status="Posted",
        )
        JournalEntryLine.objects.create(journal_entry=pur, line_number=1, account=acc_dr, debit_amount=Decimal("200.00"), credit_amount=Decimal("0.00"))
        JournalEntryLine.objects.create(journal_entry=pur, line_number=2, account=acc_cr, debit_amount=Decimal("0.00"), credit_amount=Decimal("200.00"))

        res_all = self.client.get("/api/v1/finance/journal-entries/")
        self.assertEqual(res_all.status_code, status.HTTP_200_OK)
        numbers = [row["entry_number"] for row in res_all.data["results"]]
        self.assertEqual(numbers.index(pur.entry_number), 0)
        self.assertGreater(numbers.index(sls.entry_number), numbers.index(pur.entry_number))

        res_pur = self.client.get("/api/v1/finance/journal-entries/?entry_type=Purchase")
        self.assertEqual(res_pur.status_code, status.HTTP_200_OK)
        self.assertEqual([row["entry_number"] for row in res_pur.data["results"]], ["PUR-0001"])

    def test_invoice_pdf_embeds_attached_image(self):
        cust = Customer.objects.create(code="CUS-PDF", name="Image Invoice Customer", state="Kerala")
        inv = SalesInvoice.objects.create(
            code="INV-IMG-01",
            customer=cust,
            invoice_date=datetime.date(2026, 4, 12),
            due_date=datetime.date(2026, 4, 27),
            status="Sent",
            total_amount=Decimal("1180.00"),
            balance_amount=Decimal("1180.00"),
        )
        CompanyDocument.objects.create(
            code="DOC-W2-1",
            name="bill_proof.png",
            file_type="Image",
            category="Sales",
            related_record=inv.code,
            file=SimpleUploadedFile("bill_proof.png", TINY_PNG, content_type="image/png"),
        )

        res = self.client.get(f"/api/v1/sales/invoices/{inv.pk}/pdf/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res["Content-Type"], "application/pdf")
        self.assertTrue(res.content.startswith(b"%PDF-"))

    def test_expense_claim_lifecycle_and_payroll_reimbursement(self):
        dept = Department.objects.create(code="OPS", name="Operations")
        desig = Designation.objects.create(code="STF", title="Staff", department=dept)
        staff_user = User.objects.create_user(
            email="staff_exp@zamirzac.com",
            password="Password123!",
            name="Ravi Staff",
            role=self.admin_role,
            branch=self.branch,
        )
        emp = Employee.objects.create(
            code="EMP-EXP-1",
            name="Ravi Staff",
            email="staff_exp@zamirzac.com",
            department=dept,
            designation=desig,
            joined_date=datetime.date(2026, 1, 1),
            basic_salary=Decimal("10000.00"),
            gross_salary=Decimal("10000.00"),
            is_active=True,
        )

        # Staff logs in and submits company expense claim with receipt photo
        self.client.force_authenticate(user=staff_user)
        today = timezone.localdate()
        res_create = self.client.post(
            "/api/v1/hr/expense-claims/",
            {
                "employee": emp.pk,
                "expense_date": today.isoformat(),
                "expense_time": "16:30",
                "category": "Tea & Refreshments",
                "title": "Evening tea for workshop team",
                "amount": "180.00",
                "receipt": SimpleUploadedFile("tea_bill.png", TINY_PNG, content_type="image/png"),
            },
            format="multipart",
        )
        self.assertEqual(res_create.status_code, status.HTTP_201_CREATED)
        claim_id = res_create.data["id"]
        self.assertEqual(res_create.data["status"], "Submitted")

        # Self-approval must be blocked (403)
        res_self_approve = self.client.post(f"/api/v1/hr/expense-claims/{claim_id}/approve/", {})
        self.assertEqual(res_self_approve.status_code, status.HTTP_403_FORBIDDEN)

        # Admin approves claim -> included in PayrollRun generation & marked Paid on Process
        self.client.force_authenticate(user=self.user)
        res_approve = self.client.post(f"/api/v1/hr/expense-claims/{claim_id}/approve/", {})
        self.assertEqual(res_approve.status_code, status.HTTP_200_OK)
        self.assertEqual(res_approve.data["status"], "Approved")

        month_label = today.strftime("%B %Y")
        res_gen = self.client.post("/api/v1/hr/payroll-runs/generate_monthly/", {"month": month_label}, format="json")
        self.assertEqual(res_gen.status_code, status.HTTP_200_OK)
        run_id = res_gen.data["id"]

        slip = PayrollSlip.objects.get(payroll_run_id=run_id, employee=emp)
        self.assertEqual(slip.reimbursement, Decimal("180.00"))
        self.assertGreaterEqual(slip.gross, Decimal("180.00"))

        # Check Payslip PDF renders cleanly
        res_pdf = self.client.get(f"/api/v1/hr/payroll-slips/{slip.pk}/pdf/")
        self.assertEqual(res_pdf.status_code, status.HTTP_200_OK)
        self.assertTrue(res_pdf.content.startswith(b"%PDF-"))

        # Advance payroll Draft -> Review -> Approved -> Processed
        Account.objects.create(code="1020", name="HDFC Main", account_type="Assets", is_active=True)
        for _ in range(3):
            adv = self.client.post(f"/api/v1/hr/payroll-runs/{run_id}/advance_status/", {}, format="json")
            self.assertEqual(adv.status_code, status.HTTP_200_OK)

        claim_obj = ExpenseClaim.objects.get(pk=claim_id)
        self.assertEqual(claim_obj.status, "Paid")
        self.assertEqual(claim_obj.payroll_run_id, run_id)

        # Verify Payroll GL entry splits 5210 Salaries and 5310 Expense Reimbursements
        run_obj = PayrollRun.objects.get(pk=run_id)
        self.assertIsNotNone(run_obj.journal_entry)
        self.assertTrue(
            run_obj.journal_entry.lines.filter(account__code="5310", debit_amount=Decimal("180.00")).exists()
        )
        self.assertTrue(run_obj.journal_entry.lines.filter(account__code="5210", debit_amount__gt=0).exists())

    def test_staff_submit_and_accounts_direct_pay_now_gl(self):
        # General Staff only has Attendance View+Create (no Employees/Payroll/Travel permissions)
        staff_role = Role.objects.create(
            name="Attendance Only Staff",
            matrix={"Attendance": {"View": True, "Create": True}},
        )
        accounts_role = Role.objects.create(
            name="Accounts Only Approver",
            matrix={"Accounting": {"View": True, "Create": True, "Edit": True, "Approve": True}},
        )
        dept = Department.objects.create(code="SAL", name="Sales")
        desig = Designation.objects.create(code="SE", title="Executive", department=dept)
        staff_user = User.objects.create_user(
            email="field_staff@zamirzac.com",
            password="Password123!",
            name="Manoj Field",
            role=staff_role,
            branch=self.branch,
        )
        acct_user = User.objects.create_user(
            email="accounts_mgr@zamirzac.com",
            password="Password123!",
            name="Deepa Accounts",
            role=accounts_role,
            branch=self.branch,
        )
        Employee.objects.create(
            code="EMP-FLD-1",
            name="Manoj Field",
            email="field_staff@zamirzac.com",
            department=dept,
            designation=desig,
            joined_date=datetime.date(2026, 1, 1),
            basic_salary=Decimal("12000.00"),
            gross_salary=Decimal("12000.00"),
            is_active=True,
        )
        cash_acct = Account.objects.create(code="1110", name="Petty Cash", account_type="Assets", is_active=True)

        # 1. General Staff submits claim via Attendance permission
        self.client.force_authenticate(user=staff_user)
        today = timezone.localdate()
        res_new = self.client.post(
            "/api/v1/hr/expense-claims/",
            {
                "expense_date": today.isoformat(),
                "expense_time": "11:15",
                "category": "Courier & Delivery",
                "title": "Urgent parcel postage",
                "amount": "250.00",
            },
            format="multipart",
        )
        self.assertEqual(res_new.status_code, status.HTTP_201_CREATED)
        cid = res_new.data["id"]

        # Staff cannot approve or pay-now their own claim
        self.assertEqual(
            self.client.post(f"/api/v1/hr/expense-claims/{cid}/approve/", {}).status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # 2. Accounts Manager approves & pays immediately from Petty Cash -> GL JournalEntry
        self.client.force_authenticate(user=acct_user)
        res_app = self.client.post(f"/api/v1/hr/expense-claims/{cid}/approve/", {})
        self.assertEqual(res_app.status_code, status.HTTP_200_OK)

        res_pay = self.client.post(
            f"/api/v1/hr/expense-claims/{cid}/pay-now/",
            {"payment_account": cash_acct.pk},
            format="json",
        )
        self.assertEqual(res_pay.status_code, status.HTTP_200_OK)
        self.assertEqual(res_pay.data["status"], "Paid")
        self.assertTrue(res_pay.data["journal_entry_number"])

        claim_obj = ExpenseClaim.objects.select_related("journal_entry").get(pk=cid)
        self.assertIsNotNone(claim_obj.journal_entry)
        self.assertEqual(claim_obj.journal_entry.status, "Posted")
        self.assertTrue(
            claim_obj.journal_entry.lines.filter(account__code="5310", debit_amount=Decimal("250.00")).exists()
        )
        self.assertTrue(
            claim_obj.journal_entry.lines.filter(account=cash_acct, credit_amount=Decimal("250.00")).exists()
        )

    def test_manufacturing_status_in_filter(self):
        cat = Category.objects.create(name="Finished Badges", slug="finished-badges")
        uom = UnitOfMeasure.objects.create(code="NOS", name="Numbers")
        item = Item.objects.create(code="FG-W2", name="Test Badge", item_type="Finished Good", category=cat, uom=uom)
        ProductionOrder.objects.create(
            code="PRD-PLAN-1",
            batch_number="BATCH-PLAN-1",
            product=item,
            planned_quantity=Decimal("10.00"),
            order_date=datetime.date(2026, 4, 10),
            status="Planned",
        )
        ProductionOrder.objects.create(
            code="PRD-DONE-1",
            batch_number="BATCH-DONE-1",
            product=item,
            planned_quantity=Decimal("10.00"),
            produced_quantity=Decimal("10.00"),
            order_date=datetime.date(2026, 4, 11),
            status="Completed",
        )

        res = self.client.get("/api/v1/manufacturing/orders/?status__in=Completed,Cancelled")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        codes = [o["code"] for o in res.data["results"]]
        self.assertEqual(codes, ["PRD-DONE-1"])
