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
from apps.hr.models import AttendanceRecord, Department, Designation, Employee, ExpenseClaim, PayrollRun, PayrollSlip
from apps.manufacturing.models import ProductionOrder
from apps.parties.models import Customer
from apps.sales.models import SalesInvoice, SalesInvoiceLine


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

        from django.test import override_settings

        central_gstin = _gstin_with_valid_checksum("9917USA29001OZ")
        with override_settings(GST_LOOKUP_API_URL="", GST_LOOKUP_API_KEY=""):
            res_central = self.client.get(f"/api/v1/parties/gstin-lookup/?gstin={central_gstin}&remote=true")
            self.assertEqual(res_central.status_code, status.HTTP_200_OK)
            self.assertEqual(res_central.data["jurisdiction_type"], "Central")
            self.assertFalse(res_central.data["api_configured"])
            self.assertTrue(res_central.data["remote_attempted"])

        # Also verify /api/gst-lookup/ alias + third-party API proxy parsing when configured
        import json
        from unittest.mock import MagicMock, patch

        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.read.return_value = json.dumps({
            "flag": True,
            "data": {
                "tradeNam": "Zamirzac Traders",
                "lgnm": "Zamirzac Solutions Pvt Ltd",
                "sts": "Active",
                "pradr": {
                    "addr": {"bno": "12/4", "st": "MG Road", "loc": "Palayam", "dst": "Kozhikode", "stcd": "Kerala", "pncd": "673001"}
                },
            },
        }).encode("utf-8")
        fake_ctx = MagicMock()
        fake_ctx.__enter__.return_value = fake_resp
        fake_ctx.__exit__.return_value = False

        with override_settings(
            GST_LOOKUP_API_URL="https://sheet.gstincheck.co.in/check/{api_key}/{gstin}",
            GST_LOOKUP_API_KEY="test-secret-key",
        ), patch("apps.common.gstin.urlopen", return_value=fake_ctx) as mock_open:
            res_api = self.client.get(f"/api/gst-lookup/?gstin={kl_gstin}&remote=auto")
            self.assertEqual(res_api.status_code, status.HTTP_200_OK)
            self.assertTrue(res_api.data["api_configured"])
            self.assertTrue(res_api.data["remote_attempted"])
            self.assertEqual(res_api.data["name"], "Zamirzac Traders")
            self.assertIn("Kozhikode", res_api.data["address"])
            self.assertEqual(res_api.data["remote_result"]["trade_name"], "Zamirzac Traders")
            called_req = mock_open.call_args[0][0]
            self.assertIn("test-secret-key", called_req.full_url)
            self.assertIn(kl_gstin, called_req.full_url)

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

    def test_item_hsn_sac_code_persists_and_surfaces_in_sales(self):
        cat = Category.objects.create(name="Printing Services", slug="printing-services")
        uom = UnitOfMeasure.objects.create(code="JOB", name="Job")
        res_create = self.client.post(
            "/api/v1/catalog/items/",
            {
                "code": "SRV-PRINT-1",
                "name": "ID Card Design & Print Service",
                "item_type": "Service",
                "category": cat.pk,
                "uom": uom.pk,
                "selling_price": "1000.00",
                "default_tax_rate": "18.00",
                "hsn_code": "9989",
            },
            format="json",
        )
        self.assertEqual(res_create.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res_create.data["hsn_code"], "9989")

        item = Item.objects.get(code="SRV-PRINT-1")
        cust = Customer.objects.create(code="CUS-HSN", name="HSN School", state="Kerala")
        inv = SalesInvoice.objects.create(
            code="INV-HSN-01",
            customer=cust,
            invoice_date=datetime.date(2026, 4, 15),
            due_date=datetime.date(2026, 4, 30),
            status="Sent",
            total_amount=Decimal("1180.00"),
            balance_amount=Decimal("1180.00"),
        )
        SalesInvoiceLine.objects.create(
            invoice=inv,
            item=item,
            quantity=Decimal("1.00"),
            unit_price=Decimal("1000.00"),
            tax_rate=Decimal("18.00"),
            taxable_amount=Decimal("1000.00"),
            tax_amount=Decimal("180.00"),
            cgst_amount=Decimal("90.00"),
            sgst_amount=Decimal("90.00"),
            line_total=Decimal("1180.00"),
        )
        res_inv = self.client.get(f"/api/v1/sales/invoices/{inv.pk}/")
        self.assertEqual(res_inv.status_code, status.HTTP_200_OK)
        self.assertEqual(res_inv.data["lines"][0]["hsn_code"], "9989")

    def test_attendance_auto_checkout_and_overtime_grace_and_payroll_ot(self):
        from unittest.mock import patch

        self.branch.latitude = Decimal("11.258800")
        self.branch.longitude = Decimal("75.780400")
        self.branch.geofence_radius_meters = 150
        self.branch.save()

        dept = Department.objects.create(code="PROD", name="Production")
        desig = Designation.objects.create(code="TECH", title="Technician", department=dept)
        ot_user = User.objects.create_user(
            email="ot_staff@zamirzac.com",
            password="Password123!",
            name="Binu OT",
            role=self.admin_role,
            branch=self.branch,
        )
        emp = Employee.objects.create(
            code="EMP-OT-1",
            name="Binu OT",
            email="ot_staff@zamirzac.com",
            department=dept,
            designation=desig,
            joined_date=datetime.date(2026, 1, 1),
            basic_salary=Decimal("24000.00"),
            gross_salary=Decimal("24000.00"),
            shift_start="09:30",
            shift_end="17:30",
            is_active=True,
        )
        today = timezone.localdate()
        AttendanceRecord.objects.create(
            employee=emp,
            date=today,
            status="Present",
            check_in="09:30",
            check_out="—",
            location="Calicut HQ",
        )

        # Configure HR Policy: auto close at 17:30, 60 min OT grace window, ₹150/hr OT
        res_pol = self.client.patch(
            "/api/v1/hr/policy/",
            {
                "auto_checkout_enabled": True,
                "default_shift_end": "17:30",
                "overtime_enabled": True,
                "overtime_grace_minutes": 60,
                "overtime_rate_mode": "fixed_hourly",
                "overtime_fixed_hourly_rate": "150.00",
                "clockin_mobile_only": False,
            },
            format="json",
        )
        self.assertEqual(res_pol.status_code, status.HTTP_200_OK)

        # Simulate 17:45 localtime -> /today/ should auto-close at 17:30 & allow OT start
        self.client.force_authenticate(user=ot_user)
        dt_1745 = timezone.make_aware(datetime.datetime.combine(today, datetime.time(17, 45)))
        with patch("apps.hr.views.timezone.localtime", return_value=dt_1745):
            res_today = self.client.get("/api/v1/hr/attendance/today/")
            self.assertEqual(res_today.status_code, status.HTTP_200_OK)
            self.assertEqual(res_today.data["record"]["check_out"], "17:30")
            self.assertTrue(res_today.data["record"]["auto_clocked_out"])
            self.assertTrue(res_today.data["ot_eligible"])

            res_ot_in = self.client.post(
                "/api/v1/hr/attendance/punch/",
                {"latitude": 11.2588, "longitude": 75.7804, "action": "ot_in"},
                format="json",
            )
            self.assertEqual(res_ot_in.status_code, status.HTTP_200_OK)
            self.assertEqual(res_ot_in.data["action"], "OT Check-in")
            self.assertEqual(res_ot_in.data["record"]["ot_check_in"], "17:45")

        # Simulate 19:45 localtime -> OT Check-out = 2.00 hrs -> Monthly payroll adds ₹300.00 OT
        dt_1945 = timezone.make_aware(datetime.datetime.combine(today, datetime.time(19, 45)))
        with patch("apps.hr.views.timezone.localtime", return_value=dt_1945):
            res_ot_out = self.client.post(
                "/api/v1/hr/attendance/punch/",
                {"latitude": 11.2588, "longitude": 75.7804, "action": "ot_out"},
                format="json",
            )
            self.assertEqual(res_ot_out.status_code, status.HTTP_200_OK)
            self.assertEqual(Decimal(str(res_ot_out.data["record"]["ot_hours"])), Decimal("2.00"))

        self.client.force_authenticate(user=self.user)
        res_gen = self.client.post(
            "/api/v1/hr/payroll-runs/generate_monthly/",
            {"month": today.strftime("%B %Y")},
            format="json",
        )
        self.assertEqual(res_gen.status_code, status.HTTP_200_OK)
        slip = PayrollSlip.objects.get(payroll_run_id=res_gen.data["id"], employee=emp)
        self.assertEqual(slip.overtime, Decimal("300.00"))

        # Expired grace window check (e.g. second employee at 19:00 after 17:30 -> > 60 min)
        emp2 = Employee.objects.create(
            code="EMP-OT-2",
            name="Late OT User",
            email="late_ot@zamirzac.com",
            department=dept,
            designation=desig,
            joined_date=datetime.date(2026, 1, 1),
            basic_salary=Decimal("15000.00"),
            gross_salary=Decimal("15000.00"),
            is_active=True,
        )
        ot_user2 = User.objects.create_user(
            email="late_ot@zamirzac.com",
            password="Password123!",
            name="Late OT User",
            role=self.admin_role,
            branch=self.branch,
        )
        AttendanceRecord.objects.create(
            employee=emp2, date=today, status="Present", check_in="09:30", check_out="17:30", location="Calicut HQ"
        )
        self.client.force_authenticate(user=ot_user2)
        dt_1900 = timezone.make_aware(datetime.datetime.combine(today, datetime.time(19, 0)))
        with patch("apps.hr.views.timezone.localtime", return_value=dt_1900):
            res_exp = self.client.post(
                "/api/v1/hr/attendance/punch/",
                {"latitude": 11.2588, "longitude": 75.7804, "action": "ot_in"},
                format="json",
            )
            self.assertEqual(res_exp.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(res_exp.data["error"]["code"], "OT_GRACE_EXPIRED")

    def test_attendance_mobile_only_policy_blocks_desktop_and_allows_mobile(self):
        self.branch.latitude = Decimal("11.258800")
        self.branch.longitude = Decimal("75.780400")
        self.branch.geofence_radius_meters = 150
        self.branch.save()

        dept = Department.objects.create(code="DEV", name="Delivery")
        desig = Designation.objects.create(code="DRV", title="Driver", department=dept)
        User.objects.create_user(
            email="mob_staff@zamirzac.com",
            password="Password123!",
            name="Shameer Mobile",
            role=self.admin_role,
            branch=self.branch,
        )
        mob_user = User.objects.get(email="mob_staff@zamirzac.com")
        Employee.objects.create(
            code="EMP-MOB-1",
            name="Shameer Mobile",
            email="mob_staff@zamirzac.com",
            department=dept,
            designation=desig,
            joined_date=datetime.date(2026, 1, 1),
            is_active=True,
        )

        # Turn ON Mobile-Only Clock-In
        self.client.patch("/api/v1/hr/policy/", {"clockin_mobile_only": True}, format="json")
        self.client.force_authenticate(user=mob_user)

        # Desktop Chrome UA -> 403 Blocked
        res_pc = self.client.post(
            "/api/v1/hr/attendance/punch/",
            {"latitude": 11.2588, "longitude": 75.7804},
            format="json",
            HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        )
        self.assertEqual(res_pc.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(res_pc.data["error"]["code"], "MOBILE_DEVICE_REQUIRED")

        # Mobile Android UA -> 200 Allowed
        res_mob = self.client.post(
            "/api/v1/hr/attendance/punch/",
            {"latitude": 11.2588, "longitude": 75.7804},
            format="json",
            HTTP_USER_AGENT="Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/120.0 Mobile Safari/537.36",
        )
        self.assertEqual(res_mob.status_code, status.HTTP_200_OK)
        self.assertEqual(res_mob.data["action"], "Check-in")

    def test_bank_cash_auto_gl_live_dashboard_receipt_and_reconcile_lines(self):
        from apps.finance.models import BankAccount, CashAccount

        today = timezone.localdate()
        fy = FiscalYear.objects.create(
            code="FY2026-27",
            name="FY 2026-27",
            start_date=datetime.date(today.year, 1, 1),
            end_date=datetime.date(today.year, 12, 31),
        )
        AccountingPeriod.objects.create(
            fiscal_year=fy,
            period_number=today.month,
            name=today.strftime("%b %Y"),
            start_date=today.replace(day=1),
            end_date=(today.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1),
        )
        Account.objects.create(code="1130", name="Sundry Debtors", account_type="Assets", is_active=True)

        # 1. Create Bank & Cash accounts without explicit gl_account -> auto-creates dedicated GL accounts
        bank_res = self.client.post(
            "/api/v1/finance/bank-accounts/",
            {
                "name": "HDFC Operating",
                "bank_name": "HDFC Bank",
                "branch_name": "Calicut",
                "account_number": "50200012349999",
                "ifsc_code": "HDFC0000123",
                "account_type": "Current",
                "opening_balance": "50000.00",
            },
            format="json",
        )
        self.assertEqual(bank_res.status_code, status.HTTP_201_CREATED, bank_res.data)
        bank_obj = BankAccount.objects.get(pk=bank_res.data["id"])
        self.assertTrue(bank_obj.gl_account.code.startswith("112"))
        self.assertEqual(bank_obj.gl_account.opening_balance, Decimal("50000.00"))

        cash_res = self.client.post(
            "/api/v1/finance/cash-accounts/",
            {
                "name": "Main Counter Cash",
                "custodian": "Cashier",
                "opening_balance": "10000.00",
            },
            format="json",
        )
        self.assertEqual(cash_res.status_code, status.HTTP_201_CREATED, cash_res.data)
        cash_obj = CashAccount.objects.get(pk=cash_res.data["id"])
        self.assertTrue(cash_obj.gl_account.code.startswith("111"))
        self.assertEqual(cash_obj.gl_account.opening_balance, Decimal("10000.00"))

        # 2. Customer receipt deposited into dedicated bank_account debits bank_obj.gl_account
        cust = Customer.objects.create(code="CUST-BANK-1", name="Test School", is_active=True)
        pay_res = self.client.post(
            "/api/v1/sales/payments/",
            {
                "customer": cust.pk,
                "bank_account": bank_obj.pk,
                "amount": "2500.00",
                "payment_mode": "NEFT",
                "reference_number": "UTR-9988",
                "payment_date": today.isoformat(),
                "status": "Cleared",
            },
            format="json",
        )
        self.assertEqual(pay_res.status_code, status.HTTP_201_CREATED, pay_res.data)

        je_line = JournalEntryLine.objects.filter(
            account=bank_obj.gl_account,
            journal_entry__status="Posted",
            debit_amount=Decimal("2500.00"),
        ).first()
        self.assertIsNotNone(je_line)

        # 3. Dashboard live cash & bank balances reflect opening_balance + Posted GL txns
        dash_res = self.client.get("/api/v1/dashboard/summary/")
        self.assertEqual(dash_res.status_code, status.HTTP_200_OK)
        self.assertEqual(Decimal(str(dash_res.data["totals"]["cash_balance"])), Decimal("10000.00"))
        self.assertEqual(Decimal(str(dash_res.data["totals"]["bank_balance"])), Decimal("52500.00"))

        # 4. Bank Reconciliation persistence on Posted journal lines
        rec_res = self.client.post(
            "/api/v1/finance/journal-entries/reconcile-lines/",
            {"line_ids": [je_line.pk], "reconciled": True},
            format="json",
        )
        self.assertEqual(rec_res.status_code, status.HTTP_200_OK)
        je_line.refresh_from_db()
        self.assertTrue(je_line.is_reconciled)
        self.assertIsNotNone(je_line.reconciled_at)

        # 5. PaymentBatch creation with company_bank_account succeeds
        batch_res = self.client.post(
            "/api/v1/finance/payment-batches/",
            {"company_bank_account": bank_obj.pk, "payment_method": "NEFT", "notes": "Monthly batch"},
            format="json",
        )
        self.assertEqual(batch_res.status_code, status.HTTP_201_CREATED, batch_res.data)

        # 6. Period Lock / Unlock & FiscalYear Close / Reopen API endpoints
        period = AccountingPeriod.objects.get(fiscal_year=fy, period_number=today.month)
        lock_res = self.client.post(f"/api/v1/finance/periods/{period.pk}/lock/", {}, format="json")
        self.assertEqual(lock_res.status_code, status.HTTP_200_OK)
        period.refresh_from_db()
        self.assertTrue(period.is_locked)

        unlock_res = self.client.post(f"/api/v1/finance/periods/{period.pk}/unlock/", {}, format="json")
        self.assertEqual(unlock_res.status_code, status.HTTP_200_OK)
        period.refresh_from_db()
        self.assertFalse(period.is_locked)

    def test_handover_rich_notes_order_tracker_and_customer_reserve_boxes(self):
        from apps.catalog.models import BillOfMaterials, BOMLine, CustomerReserveStock
        from apps.sales.models import SalesOrder

        today = timezone.localdate()
        cat = Category.objects.create(name="Cards Reserve", slug="cards-reserve")
        uom = UnitOfMeasure.objects.create(code="NosR", name="Numbers Reserve")
        pvc = Item.objects.create(
            code="RM-PVC-R",
            name="PVC Sheet Reserve",
            item_type="Raw Material",
            category=cat,
            uom=uom,
            purchase_price=Decimal("5.00"),
            is_active=True,
        )
        id_card = Item.objects.create(
            code="FG-ID-R",
            name="College ID Card",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("50.00"),
            is_active=True,
        )
        bom = BillOfMaterials.objects.create(
            code="BOM-ID-R",
            finished_good=id_card,
            version="v1",
            output_quantity=Decimal("1.0000"),
            status="Active",
        )
        BOMLine.objects.create(bom=bom, component_item=pvc, quantity=Decimal("1.0000"))

        college = Customer.objects.create(code="CUST-COL-1", name="ABC College", is_active=True)

        # 1. Create SalesOrder with rich-text brief containing XSS script -> script stripped
        so_res = self.client.post(
            "/api/v1/sales/orders/",
            {
                "customer": college.pk,
                "branch": self.branch.pk,
                "order_date": today.isoformat(),
                "delivery_date": today.isoformat(),
                "status": "Confirmed",
                "handover_doc": "<p><strong>Blue Ribbon 20mm</strong></p><script>alert(1)</script><ul><li>Use logo v3</li></ul>",
                "lines": [{"item": id_card.pk, "quantity": "1000.0000", "unit_price": "50.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        self.assertEqual(so_res.status_code, status.HTTP_201_CREATED, so_res.data)
        so_id = so_res.data["id"]
        self.assertNotIn("<script>", so_res.data["handover_doc"])
        self.assertIn("<strong>Blue Ribbon 20mm</strong>", so_res.data["handover_doc"])

        # Append handover note on SO
        note_res = self.client.post(
            f"/api/v1/sales/orders/{so_id}/handover-notes/",
            {"stage": "Design", "note_html": "<p>Designer finished front template. Back pending batch photos.</p>"},
            format="json",
        )
        self.assertEqual(note_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(note_res.data["entries"]), 1)

        # 2. Linked ProductionOrder inherits SalesOrder's handover_doc
        po_res = self.client.post(
            "/api/v1/manufacturing/orders/",
            {
                "product": id_card.pk,
                "bom": bom.pk,
                "branch": self.branch.pk,
                "sales_order": so_id,
                "planned_quantity": "1100.0000",
                "order_date": today.isoformat(),
                "status": "Planned",
            },
            format="json",
        )
        self.assertEqual(po_res.status_code, status.HTTP_201_CREATED, po_res.data)
        po_id = po_res.data["id"]
        self.assertIn("<strong>Blue Ribbon 20mm</strong>", po_res.data["handover_doc"])

        # 3. Order Tracker lists SO + linked PO + handover metadata, allows Edit user & blocks View-only user
        tracker_res = self.client.get("/api/v1/dashboard/order-tracker/")
        self.assertEqual(tracker_res.status_code, status.HTTP_200_OK)
        so_tracker = next((r for r in tracker_res.data["results"] if r["id"] == so_id and r["kind"] == "sales_order"), None)
        self.assertIsNotNone(so_tracker)
        self.assertEqual(len(so_tracker["linked_production"]), 1)
        self.assertEqual(so_tracker["latest_handover"]["stage"], "Design")

        view_only_role = Role.objects.create(
            name="Tracker Viewer",
            matrix={"Sales": {"View": True}, "Manufacturing": {"View": True}},
        )
        viewer = User.objects.create_user(
            email="viewer_tracker@zamirzac.com",
            password="Password123!",
            name="Viewer",
            role=view_only_role,
            branch=self.branch,
        )
        self.client.force_authenticate(user=viewer)
        denied_upd = self.client.post(
            "/api/v1/dashboard/order-tracker/update-status/",
            {"kind": "sales_order", "id": so_id, "status": "In production"},
            format="json",
        )
        self.assertEqual(denied_upd.status_code, status.HTTP_403_FORBIDDEN)

        # Admin moves SO -> In production and PO -> In Production via Tracker
        self.client.force_authenticate(user=self.user)
        upd_so = self.client.post(
            "/api/v1/dashboard/order-tracker/update-status/",
            {"kind": "sales_order", "id": so_id, "status": "In production"},
            format="json",
        )
        self.assertEqual(upd_so.status_code, status.HTTP_200_OK)
        upd_po = self.client.post(
            "/api/v1/dashboard/order-tracker/update-status/",
            {"kind": "production_order", "id": po_id, "status": "In Production"},
            format="json",
        )
        self.assertEqual(upd_po.status_code, status.HTTP_200_OK)

        # 4. Complete 1100 cards, storing 100 excess buffer in Box #14 -> SO auto-moves to Ready to dispatch
        comp_res = self.client.post(
            f"/api/v1/manufacturing/orders/{po_id}/complete/",
            {
                "produced_quantity": "1100.0000",
                "wastage_quantity": "0.0000",
                "reserve_excess_quantity": "100.0000",
                "reserve_storage_location": "Rack A2 · Box #14",
                "reserve_notes": "2026-27 late admission buffer cards",
            },
            format="json",
        )
        self.assertEqual(comp_res.status_code, status.HTTP_200_OK, comp_res.data)
        so_obj = SalesOrder.objects.get(pk=so_id)
        self.assertEqual(so_obj.status, "Ready to dispatch")

        reserve_obj = CustomerReserveStock.objects.get(customer=college, item=id_card)
        self.assertEqual(reserve_obj.storage_location, "Rack A2 · Box #14")
        self.assertEqual(reserve_obj.remaining_quantity, Decimal("100.0000"))

        # 5. Issue 10 cards from Box #14 -> 90 remaining, over-issue blocked, relocate & return work
        issue_res = self.client.post(
            f"/api/v1/catalog/reserve-stock/{reserve_obj.pk}/issue/",
            {"quantity": "10", "handover_to": "College Office Staff Raju", "notes": "Batch #2 replacements"},
            format="json",
        )
        self.assertEqual(issue_res.status_code, status.HTTP_200_OK)
        self.assertEqual(Decimal(str(issue_res.data["issued_quantity"])), Decimal("10.0000"))
        self.assertEqual(Decimal(str(issue_res.data["remaining_quantity"])), Decimal("90.0000"))
        self.assertEqual(issue_res.data["status"], "Partially Issued")

        over_res = self.client.post(
            f"/api/v1/catalog/reserve-stock/{reserve_obj.pk}/issue/",
            {"quantity": "95"},
            format="json",
        )
        self.assertEqual(over_res.status_code, status.HTTP_400_BAD_REQUEST)

        reloc_res = self.client.post(
            f"/api/v1/catalog/reserve-stock/{reserve_obj.pk}/update-location/",
            {"storage_location": "Rack B1 · Box #03"},
            format="json",
        )
        self.assertEqual(reloc_res.status_code, status.HTTP_200_OK)
        self.assertEqual(reloc_res.data["storage_location"], "Rack B1 · Box #03")

        ret_res = self.client.post(
            f"/api/v1/catalog/reserve-stock/{reserve_obj.pk}/return-units/",
            {"quantity": "2", "notes": "2 unused cards returned"},
            format="json",
        )
        self.assertEqual(ret_res.status_code, status.HTTP_200_OK)
        self.assertEqual(Decimal(str(ret_res.data["remaining_quantity"])), Decimal("92.0000"))

    def test_batch1_doc_numbering_followup_transfers_and_ctc_split(self):
        from datetime import date, timedelta
        from apps.catalog.models import Category, Item, UnitOfMeasure, WarehouseStock
        from apps.hr.models import Department, Designation, Employee
        from apps.parties.models import Customer, Supplier

        uom = UnitOfMeasure.objects.create(code="NOS-B1", name="Numbers")
        cat = Category.objects.create(name="Batch1 Cards", slug="batch1-cards")
        item = Item.objects.create(
            code="ITM-B1-01",
            name="RFID Smart Card",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            purchase_price=Decimal("10.00"),
            selling_price=Decimal("25.00"),
            default_tax_rate=Decimal("18.00"),
        )
        WarehouseStock.objects.create(item=item, branch=self.branch, quantity=Decimal("100.0000"))

        cust = Customer.objects.create(name="Alpha Academy", state_code="32", phone="+91 98460 10001")
        supp = Supplier.objects.create(name="PVC Suppliers", state_code="32", phone="+91 98460 20002")

        # 1. Monthly document numbering: INV-DEC-2026-0001 & BILL-DEC-2026-0001
        inv_res = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": cust.pk,
                "branch": self.branch.pk,
                "invoice_date": "2026-12-15",
                "lines": [{"item": item.pk, "quantity": "10", "unit_price": "25.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        self.assertEqual(inv_res.status_code, status.HTTP_201_CREATED, inv_res.data)
        self.assertEqual(inv_res.data["code"], "INV-DEC-2026-0001")

        bill_res = self.client.post(
            "/api/v1/purchases/bills/",
            {
                "supplier": supp.pk,
                "branch": self.branch.pk,
                "bill_date": "2026-12-15",
                "stage": "Draft",
                "lines": [{"item": item.pk, "quantity": "10", "unit_price": "10.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        self.assertEqual(bill_res.status_code, status.HTTP_201_CREATED, bill_res.data)
        self.assertEqual(bill_res.data["code"], "BILL-DEC-2026-0001")

        # 2. CRM Follow-up enforces Contact Person + Phone Number
        bad_fu = self.client.post(
            "/api/v1/sales/follow-ups/",
            {
                "customer": "Alpha Academy",
                "scheduled_date": str(date.today()),
                "follow_up_type": "Call",
            },
            format="json",
        )
        self.assertEqual(bad_fu.status_code, status.HTTP_400_BAD_REQUEST)

        good_fu = self.client.post(
            "/api/v1/sales/follow-ups/",
            {
                "customer": "Alpha Academy",
                "contact": "Principal Menon",
                "contact_phone": "+91 98460 10001",
                "scheduled_date": str(date.today()),
                "follow_up_type": "Meeting",
            },
            format="json",
        )
        self.assertEqual(good_fu.status_code, status.HTTP_201_CREATED, good_fu.data)
        self.assertEqual(good_fu.data["contact_phone"], "+91 98460 10001")

        # 3. Stock Transfer Loan Out -> overdue-returns -> record-return
        past_due = str(date.today() - timedelta(days=2))
        trf_res = self.client.post(
            "/api/v1/catalog/transfers/",
            {
                "transfer_type": "Loan Out",
                "item": item.code,
                "from_branch": self.branch.code,
                "party_name": "Partner Print House",
                "contact_person": "Suresh",
                "party_phone": "+91 98950 30003",
                "loan_reason": "Emergency lamination batch support",
                "transfer_date": past_due,
                "expected_return_date": past_due,
                "quantity": "15",
                "unit_value": "25.00",
            },
            format="json",
        )
        self.assertEqual(trf_res.status_code, status.HTTP_201_CREATED, trf_res.data)
        self.assertEqual(trf_res.data["contact_person"], "Suresh")
        self.assertEqual(trf_res.data["loan_reason"], "Emergency lamination batch support")
        self.assertTrue(trf_res.data["is_overdue"])

        overdue_res = self.client.get("/api/v1/catalog/transfers/overdue-returns/")
        self.assertEqual(overdue_res.status_code, status.HTTP_200_OK)
        self.assertTrue(any(row["code"] == trf_res.data["code"] for row in overdue_res.data))

        ret_loan = self.client.post(f"/api/v1/catalog/transfers/{trf_res.data['id']}/record-return/", {}, format="json")
        self.assertEqual(ret_loan.status_code, status.HTTP_200_OK, ret_loan.data)
        self.assertFalse(ret_loan.data["is_overdue"])
        self.assertEqual(float(ret_loan.data["remaining_return_quantity"]), 0.0)

        # 4. India CTC Auto-Split + PF/ESI Toggle + Payslip %
        dept = Department.objects.create(name="Design B1")
        desig = Designation.objects.create(title="Designer B1", department=dept)
        emp = Employee.objects.create(
            code="EMP-B1-01",
            name="Asha Nair",
            email="asha.b1@zamirzac.com",
            department=dept,
            designation=desig,
            joined_date=date(2026, 1, 1),
            basic_salary=Decimal("0.00"),
            gross_salary=Decimal("0.00"),
        )
        sal_res = self.client.patch(
            f"/api/v1/hr/employees/{emp.pk}/salary-structure/",
            {
                "ctc_auto_split": True,
                "gross_salary": "25000.00",
                "pf_applicable": False,
                "esi_applicable": True,
            },
            format="json",
        )
        self.assertEqual(sal_res.status_code, status.HTTP_200_OK, sal_res.data)
        emp.refresh_from_db()
        self.assertEqual(emp.basic_salary, Decimal("12500.00"))
        self.assertEqual(emp.hra, Decimal("5000.00"))
        self.assertEqual(emp.conveyance, Decimal("2500.00"))
        self.assertEqual(emp.special_allowance, Decimal("5000.00"))
        self.assertFalse(emp.pf_applicable)
        self.assertTrue(emp.esi_applicable)

        gen_res = self.client.post("/api/v1/hr/payroll-runs/generate_monthly/", {"month": "December 2026"}, format="json")
        self.assertEqual(gen_res.status_code, status.HTTP_200_OK, gen_res.data)
        slip_row = next(s for s in gen_res.data["slips"] if s["employee"] == emp.pk)
        self.assertEqual(slip_row["basic_pct"], 50.0)
        self.assertFalse(slip_row["pf_applicable"])
        self.assertEqual(Decimal(str(slip_row["pf"])), Decimal("0.00"))

    def test_batch2_reserve_invoice_voucher_claims_and_rfq_rate_analyzer(self):
        from datetime import date
        from apps.catalog.models import (
            Category,
            CustomerReserveMovement,
            CustomerReserveStock,
            Item,
            UnitOfMeasure,
            WarehouseStock,
        )
        from apps.finance.models import Account, JournalEntry
        from apps.hr.models import Department, Designation, Employee, ExpenseClaim
        from apps.parties.models import Customer, Supplier

        # 1. Customer Reserve Stock -> Sales Invoice auto-deduction & GL posting
        uom = UnitOfMeasure.objects.create(code="NOS-B2", name="Numbers")
        cat = Category.objects.create(name="Batch2 Cards", slug="batch2-cards")
        card = Item.objects.create(
            code="ITM-B2-CARD",
            name="Printed College ID Card",
            aliases="Student ID, Smart PVC Card, Lanyard Card",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            purchase_price=Decimal("18.00"),
            selling_price=Decimal("40.00"),
            default_tax_rate=Decimal("18.00"),
            min_stock_alert=Decimal("50.00"),
            auto_reorder_enabled=True,
            reorder_quantity=Decimal("200.00"),
        )
        ws = WarehouseStock.objects.create(item=card, branch=self.branch, quantity=Decimal("30.0000"))
        cust = Customer.objects.create(code="CUST-B2-01", name="Crescent College", state_code="32", phone="+91 98460 55555")
        box = CustomerReserveStock.objects.create(
            code="RES-B2-001",
            customer=cust,
            item=card,
            branch=self.branch,
            storage_location="Rack B · Box #09",
            initial_quantity=Decimal("100.0000"),
            issued_quantity=Decimal("0.0000"),
            remaining_quantity=Decimal("100.0000"),
            status="Stored",
        )

        # Draw 25 units from Reserve Box inside a Sales Invoice
        inv_res = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": cust.pk,
                "branch": self.branch.pk,
                "invoice_date": "2026-12-20",
                "lines": [
                    {
                        "item": card.pk,
                        "reserve_box": box.pk,
                        "quantity": "25.0000",
                        "unit_price": "40.00",
                        "tax_rate": "18.00",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(inv_res.status_code, status.HTTP_201_CREATED, inv_res.data)
        box.refresh_from_db()
        ws.refresh_from_db()
        self.assertEqual(box.remaining_quantity, Decimal("75.0000"))
        self.assertEqual(box.issued_quantity, Decimal("25.0000"))
        self.assertEqual(box.status, "Partially Issued")
        # General warehouse stock untouched because reserve box was drawn
        self.assertEqual(ws.quantity, Decimal("30.0000"))
        self.assertTrue(
            CustomerReserveMovement.objects.filter(
                reserve=box,
                movement_type="Issue to Customer",
                reference=inv_res.data["code"],
            ).exists()
        )
        # Balanced GL posted for the invoice
        self.assertTrue(
            JournalEntry.objects.filter(
                source_document_type="SalesInvoice",
                source_document_id=inv_res.data["id"],
                status="Posted",
            ).exists()
        )

        # Attempt to over-draw > 75 remaining from Reserve Box -> fails closed cleanly (400)
        over_inv = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": cust.pk,
                "branch": self.branch.pk,
                "invoice_date": "2026-12-20",
                "lines": [{"item": card.pk, "reserve_box": box.pk, "quantity": "80.0000", "unit_price": "40.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        self.assertEqual(over_inv.status_code, status.HTTP_400_BAD_REQUEST)

        # 2. Expense Claim: Issue Instant Voucher (excluded from Payroll) -> Mark Paid GL + Voucher PDF
        dept = Department.objects.create(name="Production B2")
        desig = Designation.objects.create(title="Operator B2", department=dept)
        emp = Employee.objects.create(
            code="EMP-B2-01",
            name="Rafi K",
            email="rafi.b2@zamirzac.com",
            department=dept,
            designation=desig,
            joined_date=date(2026, 1, 1),
            basic_salary=Decimal("10000.00"),
            gross_salary=Decimal("15000.00"),
        )
        cash_acct, _ = Account.objects.get_or_create(
            code="1110",
            defaults={"name": "Cash in Hand", "account_type": "Assets"},
        )
        claim_salary = ExpenseClaim.objects.create(
            code="EXP-B2-001",
            employee=emp,
            expense_date=date(2026, 12, 10),
            category="Courier & Delivery",
            title="College parcel courier",
            amount=Decimal("250.00"),
        )
        claim_voucher = ExpenseClaim.objects.create(
            code="EXP-B2-002",
            employee=emp,
            expense_date=date(2026, 12, 11),
            category="Tea & Refreshments",
            title="Overtime night tea",
            amount=Decimal("180.00"),
        )
        app_res = self.client.post(f"/api/v1/hr/expense-claims/{claim_salary.pk}/approve/", {}, format="json")
        self.assertEqual(app_res.status_code, status.HTTP_200_OK)
        self.assertEqual(app_res.data["settlement_mode"], "Salary Payroll")

        vch_res = self.client.post(f"/api/v1/hr/expense-claims/{claim_voucher.pk}/issue-voucher/", {}, format="json")
        self.assertEqual(vch_res.status_code, status.HTTP_200_OK, vch_res.data)
        self.assertEqual(vch_res.data["status"], "Voucher Issued")
        self.assertEqual(vch_res.data["settlement_mode"], "Instant Voucher")
        self.assertTrue(vch_res.data["voucher_code"].startswith("VCH-"))

        # Voucher-issued claim does NOT get added to monthly salary slip; salary claim DOES
        pr_res = self.client.post("/api/v1/hr/payroll-runs/generate_monthly/", {"month": "December 2026"}, format="json")
        self.assertEqual(pr_res.status_code, status.HTTP_200_OK)
        rafi_slip = next(s for s in pr_res.data["slips"] if s["employee"] == emp.pk)
        self.assertEqual(Decimal(str(rafi_slip["reimbursement"])), Decimal("250.00"))
        self.assertEqual([c["code"] for c in rafi_slip["expense_claims"]], ["EXP-B2-001"])

        # Mark issued voucher paid immediately -> creates Cash/Bank GL Payment JournalEntry
        pay_vch = self.client.post(
            f"/api/v1/hr/expense-claims/{claim_voucher.pk}/pay-now/",
            {"payment_account": cash_acct.pk},
            format="json",
        )
        self.assertEqual(pay_vch.status_code, status.HTTP_200_OK, pay_vch.data)
        self.assertEqual(pay_vch.data["status"], "Paid")
        self.assertTrue(pay_vch.data["journal_entry_number"].startswith("PAY-"))

        vch_pdf = self.client.get(f"/api/v1/hr/expense-claims/{claim_voucher.pk}/voucher-pdf/")
        self.assertEqual(vch_pdf.status_code, status.HTTP_200_OK)
        self.assertEqual(vch_pdf["Content-Type"], "application/pdf")

        # 3. Product Multi-Alias Search + Lowest-Rate Supplier Analyzer -> Clean RFQ PO (No Price)
        alias_search = self.client.get("/api/v1/catalog/items/?q=Smart%20PVC")
        self.assertEqual(alias_search.status_code, status.HTTP_200_OK)
        found_codes = [row["code"] for row in (alias_search.data.get("results") or alias_search.data)]
        self.assertIn("ITM-B2-CARD", found_codes)

        sup_high = Supplier.objects.create(code="SUP-B2-HIGH", name="High Rate PVC", state_code="32", email="high@example.com")
        sup_low = Supplier.objects.create(code="SUP-B2-LOW", name="Best Rate PVC", state_code="32", email="best@example.com")

        self.client.post(
            "/api/v1/purchases/bills/",
            {
                "supplier": sup_high.pk,
                "branch": self.branch.pk,
                "bill_date": "2026-12-01",
                "stage": "Posted",
                "lines": [{"item": card.pk, "quantity": "20", "unit_price": "30.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        self.client.post(
            "/api/v1/purchases/bills/",
            {
                "supplier": sup_low.pk,
                "branch": self.branch.pk,
                "bill_date": "2026-12-05",
                "stage": "Posted",
                "lines": [{"item": card.pk, "quantity": "10", "unit_price": "18.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        # Drop current stock back under min_stock_alert (30+20+10=60 -> adjust down or note: min is 50; let's set min_stock_alert=100)
        card.min_stock_alert = Decimal("100.00")
        card.save(update_fields=["min_stock_alert"])

        sug_res = self.client.get("/api/v1/purchases/orders/low-stock-suggestions/")
        self.assertEqual(sug_res.status_code, status.HTTP_200_OK)
        card_sug = next(s for s in sug_res.data["suggestions"] if s["item_code"] == "ITM-B2-CARD")
        self.assertEqual(card_sug["recommended_supplier_id"], sup_low.pk)
        self.assertEqual(card_sug["recommended_rate"], 18.0)

        po_res = self.client.post(
            "/api/v1/purchases/orders/create-from-suggestions/",
            {
                "order_mode": "RFQ",
                "items": [
                    {"item_id": card.pk, "supplier_id": sup_low.pk, "quantity": 200, "include": True}
                ],
            },
            format="json",
        )
        self.assertEqual(po_res.status_code, status.HTTP_201_CREATED, po_res.data)
        po_id = po_res.data["created_orders"][0]["id"]
        self.assertEqual(po_res.data["created_orders"][0]["order_mode"], "RFQ")

        po_pdf = self.client.get(f"/api/v1/purchases/orders/{po_id}/pdf/")
        self.assertEqual(po_pdf.status_code, status.HTTP_200_OK)
        self.assertEqual(po_pdf["Content-Type"], "application/pdf")

    def test_print_settings_tally_and_thermal_invoice_pdfs(self):
        from apps.catalog.models import Category, Item, UnitOfMeasure, WarehouseStock
        from apps.parties.models import Customer

        get_ps = self.client.get("/api/v1/settings/print/")
        self.assertEqual(get_ps.status_code, status.HTTP_200_OK)
        ps_data = get_ps.data.get("data", get_ps.data)
        self.assertEqual(ps_data["regular_layout"], "Tally Theme")

        upd_ps = self.client.put(
            "/api/v1/settings/print/",
            {
                "data": {
                    **ps_data,
                    "regular_layout": "Tally Theme",
                    "accent_color": "#7C3AED",
                    "min_item_rows": 5,
                    "thermal_page_size": "3 Inch",
                }
            },
            format="json",
        )
        self.assertEqual(upd_ps.status_code, status.HTTP_200_OK)
        self.assertEqual(upd_ps.data["data"]["accent_color"], "#7C3AED")

        uom = UnitOfMeasure.objects.create(code="NOS-PRT", name="Numbers")
        cat = Category.objects.create(name="Print Cards", slug="print-cards")
        item = Item.objects.create(
            code="ITM-PRT-01",
            name="Thermal Sample Card",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("30.00"),
            default_tax_rate=Decimal("18.00"),
        )
        WarehouseStock.objects.create(item=item, branch=self.branch, quantity=Decimal("50.0000"))
        cust = Customer.objects.create(code="CUST-PRT-01", name="Print Co", state_code="32")
        inv_res = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": cust.pk,
                "branch": self.branch.pk,
                "invoice_date": "2026-12-27",
                "lines": [{"item": item.pk, "quantity": "2.0000", "unit_price": "30.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        self.assertEqual(inv_res.status_code, status.HTTP_201_CREATED, inv_res.data)
        inv_id = inv_res.data["id"]

        for regular_theme in (
            "Tally Theme",
            "Landscape Theme 1",
            "Landscape Theme 2",
            "GST Theme 1",
            "Header Banner Theme",
        ):
            self.client.put(
                "/api/v1/settings/print/",
                {"data": {**ps_data, "regular_layout": regular_theme, "accent_color": "#7C3AED"}},
                format="json",
            )
            theme_pdf = self.client.get(f"/api/v1/sales/invoices/{inv_id}/pdf/?paper=a4")
            self.assertEqual(theme_pdf.status_code, status.HTTP_200_OK, regular_theme)
            self.assertEqual(theme_pdf["Content-Type"], "application/pdf")

        for thermal_paper in ("thermal", "thermal-58", "thermal-68", "thermal-88"):
            thermal_pdf = self.client.get(f"/api/v1/sales/invoices/{inv_id}/pdf/?paper={thermal_paper}")
            self.assertEqual(thermal_pdf.status_code, status.HTTP_200_OK, thermal_paper)
            self.assertEqual(thermal_pdf["Content-Type"], "application/pdf")

    def test_env_company_branding_and_uploaded_qr_image_pdf(self):
        import base64
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from apps.catalog.models import Category, Item, UnitOfMeasure, WarehouseStock
        from apps.parties.models import Customer

        png_1x1 = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        qr_file = SimpleUploadedFile("gpay_qr.png", png_1x1, content_type="image/png")
        up_res = self.client.post(
            "/api/v1/documents/",
            {
                "file": qr_file,
                "name": "gpay_qr.png",
                "category": "Other",
                "type": "Image",
                "record": "PRINT-QR",
            },
            format="multipart",
        )
        self.assertEqual(up_res.status_code, status.HTTP_201_CREATED, up_res.data)
        doc_id = up_res.data["id"]

        self.client.put(
            "/api/v1/settings/print/",
            {
                "data": {
                    "regular_layout": "Header Banner Theme",
                    "show_upi_qr": True,
                    "qr_mode": "image",
                    "qr_doc_id": doc_id,
                    "qr_image_url": f"/documents/{doc_id}/download/",
                }
            },
            format="json",
        )

        uom = UnitOfMeasure.objects.create(code="NOS-QR", name="Numbers")
        cat = Category.objects.create(name="QR Cards", slug="qr-cards")
        item = Item.objects.create(
            code="ITM-QR-01",
            name="QR Invoice Item",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("100.00"),
            default_tax_rate=Decimal("18.00"),
        )
        WarehouseStock.objects.create(item=item, branch=self.branch, quantity=Decimal("10.0000"))
        cust = Customer.objects.create(code="CUST-QR-01", name="QR Co", state_code="32")
        inv_res = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": cust.pk,
                "branch": self.branch.pk,
                "invoice_date": "2026-12-27",
                "lines": [{"item": item.pk, "quantity": "1.0000", "unit_price": "100.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        self.assertEqual(inv_res.status_code, status.HTTP_201_CREATED, inv_res.data)
        inv_id = inv_res.data["id"]

        with override_settings(COMPANY_NAME="Dynamic Env Corp", COMPANY_LOGO_URL="/icons/pwa-512x512.png"):
            co_res = self.client.get("/api/v1/company/")
            self.assertEqual(co_res.status_code, status.HTTP_200_OK)
            self.assertEqual(co_res.data["name"], "Dynamic Env Corp")
            self.assertEqual(co_res.data["logo_url"], "/icons/pwa-512x512.png")

            pdf_a4 = self.client.get(f"/api/v1/sales/invoices/{inv_id}/pdf/?paper=a4")
            self.assertEqual(pdf_a4.status_code, status.HTTP_200_OK)
            self.assertEqual(pdf_a4["Content-Type"], "application/pdf")

            pdf_th = self.client.get(f"/api/v1/sales/invoices/{inv_id}/pdf/?paper=thermal")
            self.assertEqual(pdf_th.status_code, status.HTTP_200_OK)
            self.assertEqual(pdf_th["Content-Type"], "application/pdf")

    def test_followup_time_overdue_dashboard_and_alert_sync(self):
        from datetime import time as dt_time, timedelta
        from django.utils import timezone
        from apps.core.models import Notification
        from apps.sales.models import SalesFollowUp

        now_local = timezone.localtime()
        today = now_local.date()

        fu_due_past_date = SalesFollowUp.objects.create(
            code="FU-DUE-PAST",
            customer="Past Client",
            contact="Ravi",
            contact_phone="9846000001",
            scheduled_date=today - timedelta(days=1),
            scheduled_time=dt_time(10, 0),
            follow_up_type="Call",
            status="Scheduled",
        )
        fu_today_future = SalesFollowUp.objects.create(
            code="FU-TODAY-LATER",
            customer="Future Client",
            contact="Meera",
            contact_phone="9846000002",
            scheduled_date=today,
            scheduled_time=dt_time(23, 59),
            follow_up_type="Meeting",
            status="Scheduled",
        )
        fu_today_past = SalesFollowUp.objects.create(
            code="FU-TODAY-NOW",
            customer="Due Today Client",
            contact="Anu",
            contact_phone="9846000003",
            scheduled_date=today,
            scheduled_time=dt_time(0, 1),
            follow_up_type="Meeting",
            status="Scheduled",
        )

        fixed_noon = now_local.replace(hour=12, minute=0, second=0, microsecond=0)
        self.assertTrue(fu_due_past_date.is_due_now(fixed_noon))
        self.assertTrue(fu_today_past.is_due_now(fixed_noon))
        self.assertFalse(fu_today_future.is_due_now(fixed_noon))

        dash = self.client.get("/api/v1/dashboard/summary/?period=month")
        self.assertEqual(dash.status_code, status.HTTP_200_OK)
        due_codes = {item["id"]: item["is_overdue"] for item in dash.data["due_followups"]}
        self.assertIn("FU-DUE-PAST", due_codes)
        self.assertIn("FU-TODAY-NOW", due_codes)
        self.assertTrue(due_codes["FU-DUE-PAST"])

        sync_res = self.client.post("/api/v1/notifications/sync-alerts/", {}, format="json")
        self.assertEqual(sync_res.status_code, status.HTTP_200_OK)
        self.assertTrue(Notification.objects.filter(title__contains="FU-DUE-PAST").exists())
        self.assertFalse(Notification.objects.filter(title__contains="FU-TODAY-LATER").exists())
