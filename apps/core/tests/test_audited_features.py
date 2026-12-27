"""
Comprehensive tests for the audited Zamirzac ERP features:
- HR policy config (late minutes, sandwich leave, vehicle rates)
- Holiday calendar CSV sample & import
- Role-based automatic salary split (Base + Role Allowance)
- Attendance duplicate check-out block & check_out_selfie separation
- Monthly payroll generation with late_deduction, sandwich_lop_days, role_allowance & A4/A5 PDF
- External stock loan transfers + A4/A5 challan PDF
- Quotation price history, edited convert_to_invoice with delivery fields, and reference Invoice PDF (A4/A5)
- CRM scheduled meeting reminder & retention cleanup tasks
"""

import datetime
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.catalog.models import Category, Item, StockMovement, StockTransfer, UnitOfMeasure, WarehouseStock
from apps.communication.tasks import cleanup_old_audit_and_log_records, dispatch_crm_meeting_reminders
from apps.core.models import AuditLog, Branch, Notification, Role, User
from apps.hr.models import (
    AttendanceRecord,
    Department,
    Designation,
    Employee,
    Holiday,
    LeaveRequest,
    LeaveType,
    PayrollSlip,
    TravelClaim,
)
from apps.parties.models import Customer
from apps.sales.models import Quotation, SalesFollowUp, SalesInvoice


class AuditedFeaturesTests(APITestCase):
    def setUp(self):
        self.branch = Branch.objects.create(
            code="HQ-TEST",
            name="Calicut HQ",
            branch_type="Headquarters",
            latitude=Decimal("11.258800"),
            longitude=Decimal("75.780400"),
            geofence_radius_meters=200,
            is_active=True,
        )
        self.branch2 = Branch.objects.create(
            code="KOCHI-WH",
            name="Kochi Depot",
            branch_type="Warehouse",
            is_active=True,
        )
        self.admin_role = Role.objects.create(
            name="Full Admin",
            matrix={
                mod: {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True, "Export": True}
                for mod in [
                    "Dashboard", "Accounting", "Sales", "Quotations", "Purchase",
                    "Inventory", "Manufacturing", "GST", "CRM", "Payroll",
                    "Reports", "Employees", "Attendance", "Automation", "Documents", "Settings",
                ]
            },
        )
        self.user = User.objects.create_user(
            email="admin_audit@zamirzac.com",
            password="Password123!",
            name="Audit Admin",
            role=self.admin_role,
            branch=self.branch,
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_authenticate(user=self.user)

        self.dept = Department.objects.create(name="HR & Admin", code="HR")
        self.desig = Designation.objects.create(
            title="HR Officer",
            code="HRO",
            department=self.dept,
            default_base_salary=Decimal("10000.00"),
            default_role_allowance=Decimal("2000.00"),
        )

    def test_hr_policy_and_own_vehicle_travel_rates(self):
        res_get = self.client.get("/api/v1/hr/policy/")
        self.assertEqual(res_get.status_code, status.HTTP_200_OK)
        self.assertIn("own_vehicle_rate_per_km", res_get.data)

        res_patch = self.client.patch(
            "/api/v1/hr/policy/",
            {
                "own_vehicle_rate_per_km": 6.5,
                "company_vehicle_rate_per_km": 0,
                "late_grace_minutes": 10,
                "sandwich_leave_enabled": True,
            },
            format="json",
        )
        self.assertEqual(res_patch.status_code, status.HTTP_200_OK)
        self.assertEqual(float(res_patch.data["own_vehicle_rate_per_km"]), 6.5)

        emp = Employee.objects.create(
            code="EMP-TRV-1",
            name="Field Rep",
            email="rep@zamirzac.com",
            department=self.dept,
            designation=self.desig,
            vehicle_type="Own Vehicle",
            gross_salary=Decimal("15000.00"),
        )
        claim_res = self.client.post(
            "/api/v1/hr/travel-claims/",
            {
                "employee": emp.id,
                "claim_date": "2026-10-10",
                "from_location": "Calicut",
                "to_location": "Malappuram",
                "km": "20.0",
                "vehicle": "Own Vehicle",
                "purpose": "School visit",
                "status": "Submitted",
            },
            format="json",
        )
        self.assertEqual(claim_res.status_code, status.HTTP_201_CREATED, claim_res.data)
        self.assertEqual(Decimal(str(claim_res.data["allowance"])), Decimal("130.00"))

    def test_role_salary_split_on_employee_create(self):
        res = self.client.post(
            "/api/v1/hr/employees/",
            {
                "code": "EMP-SPLIT-1",
                "name": "Amina HR",
                "email": "amina_hr@zamirzac.com",
                "department": self.dept.id,
                "designation": self.desig.id,
                "gross_salary": "12000.00",
                "vehicle_type": "Company Vehicle",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.data)
        emp = Employee.objects.get(code="EMP-SPLIT-1")
        self.assertEqual(emp.basic_salary, Decimal("10000.00"))
        self.assertEqual(emp.role_allowance, Decimal("2000.00"))

    def test_holiday_csv_import_sandwich_leave_late_minutes_payroll_and_pdf(self):
        sample_res = self.client.get("/api/v1/hr/holidays/sample-csv/")
        self.assertEqual(sample_res.status_code, status.HTTP_200_OK)
        self.assertIn("attachment;", sample_res["Content-Disposition"])

        csv_bytes = b"date,name,holiday_type,description\n2026-10-02,Gandhi Jayanti,Public,National holiday\n"
        upload = SimpleUploadedFile("holidays.csv", csv_bytes, content_type="text/csv")
        imp_res = self.client.post("/api/v1/hr/holidays/import-csv/", {"file": upload}, format="multipart")
        self.assertEqual(imp_res.status_code, status.HTTP_200_OK, imp_res.data)
        self.assertTrue(Holiday.objects.filter(date=datetime.date(2026, 10, 2), name="Gandhi Jayanti").exists())

        emp = Employee.objects.create(
            code="EMP-PAY-9",
            name="Salman HR",
            email="salman@zamirzac.com",
            department=self.dept,
            designation=self.desig,
            basic_salary=Decimal("10000.00"),
            role_allowance=Decimal("2000.00"),
            gross_salary=Decimal("12000.00"),
            status="Active",
        )
        self.client.patch(
            "/api/v1/hr/policy/",
            {
                "late_deduction_enabled": True,
                "late_grace_minutes": 0,
                "late_deduction_mode": "fixed_per_minute",
                "late_fixed_rate_per_minute": 10,
                "sandwich_leave_enabled": True,
                "sandwich_apply_weekly_off": True,
                "sandwich_apply_holidays": True,
                "weekly_off_days": ["Sunday"],
            },
            format="json",
        )

        # Saturday 2026-10-03 & Monday 2026-10-05 leaves -> Sunday 2026-10-04 sandwiched!
        lop_type = LeaveType.objects.create(code="LOP", name="Loss of Pay", days_per_year=0, is_paid=False)
        LeaveRequest.objects.create(
            code="LV-SW-1",
            employee=emp,
            leave_type=lop_type,
            from_date=datetime.date(2026, 10, 3),
            to_date=datetime.date(2026, 10, 3),
            days=Decimal("1.0"),
            reason="Sat off",
            status="Approved",
        )
        LeaveRequest.objects.create(
            code="LV-SW-2",
            employee=emp,
            leave_type=lop_type,
            from_date=datetime.date(2026, 10, 5),
            to_date=datetime.date(2026, 10, 5),
            days=Decimal("1.0"),
            reason="Mon off",
            status="Approved",
        )
        AttendanceRecord.objects.create(
            employee=emp,
            date=datetime.date(2026, 10, 6),
            status="Late",
            check_in="09:45",
            check_out="18:00",
            late_minutes=15,
            location="HQ",
        )

        gen_res = self.client.post(
            "/api/v1/hr/payroll-runs/generate_monthly/",
            {"month": "October 2026"},
            format="json",
        )
        self.assertIn(gen_res.status_code, (status.HTTP_200_OK, status.HTTP_201_CREATED), gen_res.data)
        slip = PayrollSlip.objects.get(employee=emp, month="October 2026")
        self.assertEqual(slip.role_allowance, Decimal("1933.33"))
        self.assertEqual(slip.late_minutes, 15)
        self.assertEqual(slip.late_deduction, Decimal("150.00"))
        self.assertGreaterEqual(slip.sandwich_lop_days, Decimal("1.0"))

        pdf_a5 = self.client.get(f"/api/v1/hr/payroll-slips/{slip.id}/pdf/?paper=a5")
        self.assertEqual(pdf_a5.status_code, status.HTTP_200_OK)
        self.assertEqual(pdf_a5["Content-Type"], "application/pdf")

    def test_punch_blocks_duplicate_checkout_and_saves_checkout_selfie(self):
        from apps.core.models import SystemSetting

        SystemSetting.objects.update_or_create(section="hr", defaults={"data": {"auto_checkout_enabled": False}})  # keep the test independent of the time of day
        emp = Employee.objects.create(
            code="EMP-PUNCH-2",
            name="Audit Admin",
            email="admin_audit@zamirzac.com",
            department=self.dept,
            designation=self.desig,
            status="Active",
        )
        sample_png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        r1 = self.client.post("/api/v1/hr/attendance/punch/", {"latitude": 11.2588, "longitude": 75.7804, "selfie": sample_png}, format="json")
        self.assertEqual(r1.status_code, status.HTTP_200_OK)
        self.assertEqual(r1.data["action"], "Check-in")

        r2 = self.client.post("/api/v1/hr/attendance/punch/", {"latitude": 11.2588, "longitude": 75.7804, "selfie": sample_png}, format="json")
        self.assertEqual(r2.status_code, status.HTTP_200_OK)
        self.assertEqual(r2.data["action"], "Check-out")

        rec = AttendanceRecord.objects.get(employee=emp, date=timezone.localdate())
        self.assertTrue(bool(rec.selfie))
        self.assertTrue(bool(rec.check_out_selfie))

        r3 = self.client.post("/api/v1/hr/attendance/punch/", {"latitude": 11.2588, "longitude": 75.7804, "selfie": sample_png}, format="json")
        self.assertEqual(r3.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r3.data["error"]["code"], "ALREADY_CLOCKED_OUT")

    def test_external_stock_loan_transfer_and_challan_pdf(self):
        cat = Category.objects.create(name="PVC", slug="pvc")
        uom = UnitOfMeasure.objects.create(code="Nos", name="Numbers")
        item = Item.objects.create(
            code="FG-LOAN-1",
            name="RFID Card",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("20.00"),
            default_tax_rate=Decimal("18.00"),
        )
        WarehouseStock.objects.create(item=item, branch=self.branch, quantity=Decimal("100.0000"))

        loan_res = self.client.post(
            "/api/v1/catalog/transfers/",
            {
                "transfer_type": "Loan Out",
                "item": "FG-LOAN-1",
                "from_branch": self.branch.code,
                "party_name": "Partner Print Press",
                "party_phone": "9876543210",
                "quantity": 25,
                "unit_value": 20,
                "notes": "Urgent borrow",
            },
            format="json",
        )
        self.assertEqual(loan_res.status_code, status.HTTP_201_CREATED, loan_res.data)
        ws = WarehouseStock.objects.get(item=item, branch=self.branch)
        self.assertEqual(ws.quantity, Decimal("75.0000"))
        self.assertTrue(StockMovement.objects.filter(item=item, movement_type="Loan Out").exists())

        trf_id = loan_res.data["id"]
        pdf_res = self.client.get(f"/api/v1/catalog/transfers/{trf_id}/pdf/?paper=a5")
        self.assertEqual(pdf_res.status_code, status.HTTP_200_OK)
        self.assertEqual(pdf_res["Content-Type"], "application/pdf")

        ret_res = self.client.post(
            "/api/v1/catalog/transfers/",
            {
                "transfer_type": "Loan Return",
                "item": "FG-LOAN-1",
                "to_branch": self.branch.code,
                "party_name": "Partner Print Press",
                "quantity": 25,
                "unit_value": 20,
            },
            format="json",
        )
        self.assertEqual(ret_res.status_code, status.HTTP_201_CREATED, ret_res.data)
        ws.refresh_from_db()
        self.assertEqual(ws.quantity, Decimal("100.0000"))

    def test_quotation_price_history_edited_convert_and_invoice_pdf_a4_a5(self):
        cust = Customer.objects.create(code="CUST-AUD-1", name="St Marys School", phone="9998887776", state="Kerala")
        cat = Category.objects.create(name="Cards", slug="cards")
        uom = UnitOfMeasure.objects.create(code="Nos", name="Numbers")
        item = Item.objects.create(
            code="FG-QT-1",
            name="Student ID Card",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("50.00"),
            default_tax_rate=Decimal("18.00"),
        )
        WarehouseStock.objects.create(item=item, branch=self.branch, quantity=Decimal("500.0000"))

        qt_res = self.client.post(
            "/api/v1/sales/quotations/",
            {
                "customer": cust.id,
                "quotation_date": "2026-10-01",
                "valid_till": "2026-10-20",
                "status": "Sent",
                "lines": [
                    {"item": item.id, "description": "Student Card", "quantity": 100, "unit_price": 45, "discount_percentage": 0, "tax_rate": 18}
                ],
            },
            format="json",
        )
        self.assertEqual(qt_res.status_code, status.HTTP_201_CREATED, qt_res.data)
        qt_id = qt_res.data["id"]

        hist_res = self.client.get(f"/api/v1/sales/quotations/price-history/?customer={cust.id}")
        self.assertEqual(hist_res.status_code, status.HTTP_200_OK)
        hist_rows = hist_res.data.get("results", [])
        self.assertEqual(len(hist_rows), 1)
        self.assertEqual(Decimal(str(hist_rows[0]["unit_price"])), Decimal("45.00"))

        # Edit quantity & rate while converting to invoice, plus dispatch metadata
        conv_res = self.client.post(
            f"/api/v1/sales/quotations/{qt_id}/convert/",
            {
                "delivery_mode": "Courier",
                "transport_name": "DTDC Express",
                "delivery_person": "Ramesh",
                "delivery_location": "Thrissur",
                "order_source": "WhatsApp",
                "show_previous_balance": True,
                "lines": [
                    {"item": item.id, "description": "Student Card Revised", "quantity": 120, "unit_price": 42, "discount_percentage": 0, "tax_rate": 18}
                ],
            },
            format="json",
        )
        self.assertEqual(conv_res.status_code, status.HTTP_201_CREATED, conv_res.data)
        inv = SalesInvoice.objects.get(pk=conv_res.data["id"])
        self.assertEqual(inv.delivery_mode, "Courier")
        self.assertEqual(inv.delivery_person, "Ramesh")
        self.assertEqual(inv.lines.first().quantity, Decimal("120.0000"))
        self.assertEqual(inv.lines.first().unit_price, Decimal("42.00"))
        self.assertEqual(Quotation.objects.get(pk=qt_id).status, "Converted")

        pdf_a4 = self.client.get(f"/api/v1/sales/invoices/{inv.id}/pdf/?paper=a4&show_previous_balance=true")
        self.assertEqual(pdf_a4.status_code, status.HTTP_200_OK)
        self.assertEqual(pdf_a4["Content-Type"], "application/pdf")

        pdf_a5 = self.client.get(f"/api/v1/sales/invoices/{inv.id}/pdf/?paper=a5&show_previous_balance=false")
        self.assertEqual(pdf_a5.status_code, status.HTTP_200_OK)
        self.assertEqual(pdf_a5["Content-Type"], "application/pdf")

        # Converted invoice must auto-post GL JournalEntry
        from apps.finance.models import JournalEntry
        self.assertTrue(
            JournalEntry.objects.filter(source_document_type="SalesInvoice", source_document_id=inv.id, status="Posted").exists()
        )

        # Draft invoice stays off GL until post-to-gl confirms it
        draft_res = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": cust.id,
                "invoice_date": "2026-10-02",
                "due_date": "2026-10-20",
                "status": "Draft",
                "lines": [{"item": item.id, "description": "Draft Card", "quantity": 10, "unit_price": 50, "discount_percentage": 0, "tax_rate": 18}],
            },
            format="json",
        )
        self.assertEqual(draft_res.status_code, status.HTTP_201_CREATED, draft_res.data)
        draft_id = draft_res.data["id"]
        self.assertFalse(JournalEntry.objects.filter(source_document_type="SalesInvoice", source_document_id=draft_id).exists())

        post_res = self.client.post(f"/api/v1/sales/invoices/{draft_id}/post-to-gl/", {}, format="json")
        self.assertEqual(post_res.status_code, status.HTTP_200_OK, post_res.data)
        self.assertEqual(SalesInvoice.objects.get(pk=draft_id).status, "Pending")
        self.assertTrue(
            JournalEntry.objects.filter(source_document_type="SalesInvoice", source_document_id=draft_id, status="Posted").exists()
        )

    def test_crm_meeting_reminder_and_retention_cleanup_tasks(self):
        today = timezone.localdate()
        fu = SalesFollowUp.objects.create(
            code="FU-MTG-1",
            customer="Ideal School",
            scheduled_date=today,
            scheduled_time=datetime.time(15, 0),
            follow_up_type="Meeting",
            notes="Final pricing review",
            status="Scheduled",
        )
        res = dispatch_crm_meeting_reminders()
        self.assertEqual(res["reminders_dispatched"], 1)
        fu.refresh_from_db()
        self.assertTrue(fu.reminder_sent)
        self.assertTrue(Notification.objects.filter(title__icontains="Ideal School").exists())

        clean = cleanup_old_audit_and_log_records()
        self.assertIn("deleted_expired_audits", clean)

    def test_direct_invoice_quotation_stock_void_and_returns_gl(self):
        from apps.catalog.models import StockMovement, WarehouseStock
        from apps.finance.gstr_service import compile_monthly_gst_data
        from apps.finance.models import JournalEntry
        from apps.parties.models import Supplier
        from apps.purchases.models import PurchaseBill, PurchaseReturn
        from apps.sales.models import CreditNote, SalesReturn

        uom = UnitOfMeasure.objects.create(code="Nos2", name="Numbers2")
        cat = Category.objects.create(name="CardsRet", slug="cards-ret")
        item = Item.objects.create(
            code="FG-RET-1",
            name="Smart PVC Card",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            purchase_price=Decimal("40.00"),
            selling_price=Decimal("100.00"),
            default_tax_rate=Decimal("18.00"),
        )
        WarehouseStock.objects.create(item=item, branch=self.branch, quantity=Decimal("100.0000"))

        sup = Supplier.objects.create(code="SUP-RET-1", name="PVC Vendor", state="Kerala", state_code="32")
        cust = Customer.objects.create(code="CUST-RET-1", name="School Ret", state="Kerala", state_code="32")
        today = timezone.localdate()

        # 1. Purchase Bill create (Confirmed) -> Post -> stock +50 = 150, GL PUR posted
        bill_res = self.client.post(
            "/api/v1/purchases/bills/",
            {
                "supplier": sup.id,
                "branch": self.branch.id,
                "bill_date": str(today),
                "stage": "Confirmed",
                "lines": [{"item": item.id, "quantity": 50, "unit_price": 40, "tax_rate": 18}],
            },
            format="json",
        )
        self.assertEqual(bill_res.status_code, status.HTTP_201_CREATED, bill_res.data)
        bill_id = bill_res.data["id"]

        # Purchase return approval blocked before bill is Posted
        pr_res = self.client.post(
            "/api/v1/purchases/returns/",
            {
                "bill": bill_id,
                "return_date": str(today),
                "reason": "Scratched cards",
                "lines": [{"item": item.id, "quantity": 10, "unit_price": 40, "tax_rate": 18}],
            },
            format="json",
        )
        self.assertEqual(pr_res.status_code, status.HTTP_201_CREATED, pr_res.data)
        pr_id = pr_res.data["id"]
        bad_approve = self.client.post(f"/api/v1/purchases/returns/{pr_id}/approve/", {}, format="json")
        self.assertEqual(bad_approve.status_code, status.HTTP_400_BAD_REQUEST)

        # Post purchase bill -> stock 150
        post_bill_res = self.client.post(f"/api/v1/purchases/bills/{bill_id}/post-bill/", {}, format="json")
        self.assertEqual(post_bill_res.status_code, status.HTTP_200_OK, post_bill_res.data)
        self.assertEqual(WarehouseStock.objects.get(item=item, branch=self.branch).quantity, Decimal("150.0000"))

        # Approve purchase return (10 Nos x 40 + 18% GST = 472) -> stock 140, Debit Note GL posted, bill balance reduced
        good_approve = self.client.post(f"/api/v1/purchases/returns/{pr_id}/approve/", {}, format="json")
        self.assertEqual(good_approve.status_code, status.HTTP_200_OK, good_approve.data)
        self.assertEqual(WarehouseStock.objects.get(item=item, branch=self.branch).quantity, Decimal("140.0000"))
        self.assertEqual(PurchaseReturn.objects.get(pk=pr_id).status, "Debit note issued")
        self.assertEqual(PurchaseBill.objects.get(pk=bill_id).balance_amount, Decimal("2360.00") - Decimal("472.00"))
        pr_je = JournalEntry.objects.filter(source_document_type="PurchaseReturn", source_document_id=pr_id, status="Posted").first()
        self.assertIsNotNone(pr_je)
        self.assertEqual(pr_je.total_debit, Decimal("472.00"))
        self.assertEqual(pr_je.total_credit, Decimal("472.00"))

        # 2. Direct Sales Invoice (Pending): 20 Nos x 100 + 18% GST = 2360 -> stock 120, GL posted
        inv_res = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": cust.id,
                "branch": self.branch.id,
                "invoice_date": str(today),
                "due_date": str(today),
                "status": "Pending",
                "lines": [{"item": item.id, "description": "PVC", "quantity": 20, "unit_price": 100, "tax_rate": 18}],
            },
            format="json",
        )
        self.assertEqual(inv_res.status_code, status.HTTP_201_CREATED, inv_res.data)
        inv_id = inv_res.data["id"]
        self.assertEqual(WarehouseStock.objects.get(item=item, branch=self.branch).quantity, Decimal("120.0000"))

        # 3. Draft Invoice stays off stock until post-to-gl, then Void restores stock + reverses GL
        draft_res = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": cust.id,
                "branch": self.branch.id,
                "invoice_date": str(today),
                "due_date": str(today),
                "status": "Draft",
                "lines": [{"item": item.id, "description": "Draft PVC", "quantity": 15, "unit_price": 100, "tax_rate": 18}],
            },
            format="json",
        )
        self.assertEqual(draft_res.status_code, status.HTTP_201_CREATED, draft_res.data)
        draft_id = draft_res.data["id"]
        self.assertEqual(WarehouseStock.objects.get(item=item, branch=self.branch).quantity, Decimal("120.0000"))

        confirm_res = self.client.post(f"/api/v1/sales/invoices/{draft_id}/post-to-gl/", {}, format="json")
        self.assertEqual(confirm_res.status_code, status.HTTP_200_OK, confirm_res.data)
        self.assertEqual(WarehouseStock.objects.get(item=item, branch=self.branch).quantity, Decimal("105.0000"))

        void_res = self.client.post(f"/api/v1/sales/invoices/{draft_id}/void/", {"reason": "Wrong entry"}, format="json")
        self.assertEqual(void_res.status_code, status.HTTP_200_OK, void_res.data)
        self.assertEqual(WarehouseStock.objects.get(item=item, branch=self.branch).quantity, Decimal("120.0000"))
        self.assertTrue(StockMovement.objects.filter(reference_document=f"{draft_res.data['code']}-VOID", direction="IN").exists())

        # 4. Sales Return (5 Nos x 100 + 18% GST = 590) -> Pending does nothing -> Approve restores stock (125),
        #    posts Credit Note GL, creates CreditNote & reduces inv balance (2360 - 590 = 1770)
        sr_res = self.client.post(
            "/api/v1/sales/returns/",
            {
                "invoice": inv_id,
                "return_date": str(today),
                "reason": "Defective print",
                "lines": [{"item": item.id, "quantity": 5, "unit_price": 100, "tax_rate": 18}],
            },
            format="json",
        )
        self.assertEqual(sr_res.status_code, status.HTTP_201_CREATED, sr_res.data)
        sr_id = sr_res.data["id"]
        self.assertEqual(WarehouseStock.objects.get(item=item, branch=self.branch).quantity, Decimal("120.0000"))

        sr_app = self.client.post(f"/api/v1/sales/returns/{sr_id}/approve/", {}, format="json")
        self.assertEqual(sr_app.status_code, status.HTTP_200_OK, sr_app.data)
        self.assertEqual(WarehouseStock.objects.get(item=item, branch=self.branch).quantity, Decimal("125.0000"))
        self.assertEqual(SalesReturn.objects.get(pk=sr_id).status, "Approved")
        self.assertEqual(SalesInvoice.objects.get(pk=inv_id).balance_amount, Decimal("1770.00"))
        sr_je = JournalEntry.objects.filter(source_document_type="SalesReturn", source_document_id=sr_id, status="Posted").first()
        self.assertIsNotNone(sr_je)
        self.assertEqual(sr_je.total_debit, Decimal("590.00"))
        self.assertEqual(sr_je.total_credit, Decimal("590.00"))

        # 5. Standalone Credit Note (Pending -> post-to-gl Adjusted 118) -> GL posted & inv balance 1652
        cn_res = self.client.post(
            "/api/v1/sales/credit-notes/",
            {
                "customer": cust.id,
                "invoice": inv_id,
                "note_date": str(today),
                "amount": "118.00",
                "reason": "Rate difference",
                "status": "Pending",
            },
            format="json",
        )
        self.assertEqual(cn_res.status_code, status.HTTP_201_CREATED, cn_res.data)
        cn_id = cn_res.data["id"]
        cn_post = self.client.post(f"/api/v1/sales/credit-notes/{cn_id}/post-to-gl/", {"status": "Adjusted"}, format="json")
        self.assertEqual(cn_post.status_code, status.HTTP_200_OK, cn_post.data)
        self.assertEqual(CreditNote.objects.get(pk=cn_id).status, "Adjusted")
        self.assertEqual(SalesInvoice.objects.get(pk=inv_id).balance_amount, Decimal("1652.00"))
        self.assertTrue(JournalEntry.objects.filter(source_document_type="CreditNote", source_document_id=cn_id, status="Posted").exists())

        # 6. GSTR net check: Outward tax (inv 360 - sr 90 - cn 18 = 252), Inward tax (bill 360 - pr 72 = 288)
        gst = compile_monthly_gst_data(today.year, today.month)
        self.assertEqual(gst["outward"]["tax"], Decimal("252.00"))
        self.assertEqual(gst["inward"]["tax"], Decimal("288.00"))
