"""
Comprehensive QA & Security Regression Test Suite.
Verifies fixes for authentication hardening, RBAC isolation, financial/inventory
immutability, validation bounds, CSV formula sanitization, and query resilience.
"""

from datetime import date
from decimal import Decimal
import pytest
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure, WarehouseStock
from apps.catalog.services import record_stock_movement
from apps.core.models import AuditLog, Branch, Notification, Role, User
from apps.finance.gstr_service import generate_gstr1_csv, generate_gstr3b_csv
from apps.finance.models import Account, BankAccount, JournalEntry, PaymentBatch
from apps.finance.services import allocate_bills_to_batch, approve_payment_batch, submit_batch_for_approval
from apps.hr.models import AttendanceRecord, Department, Designation, Employee, TravelClaim
from apps.parties.models import Customer, Supplier, SupplierBankAccount
from apps.purchases.models import PurchaseBill
from apps.sales.models import Quotation


@pytest.mark.django_db
class TestQARegressions:
    """Regression tests covering critical/high/medium QA & security fixes."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.client = APIClient()
        self.branch = Branch.objects.create(
            code="KL-QA",
            name="QA Branch",
            state="Kerala",
            state_code="32",
            latitude=Decimal("11.258800"),
            longitude=Decimal("75.780400"),
            geofence_radius_meters=150,
            is_active=True,
        )
        self.admin_role = Role.objects.create(
            name="QA Admin",
            matrix={
                mod: {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True, "Export": True}
                for mod in [
                    "Dashboard", "Accounting", "GST", "Sales", "Quotations", "CRM",
                    "Purchase", "Inventory", "Manufacturing", "Employees",
                    "Attendance", "Payroll", "Automation", "Reports", "Settings", "Documents",
                ]
            },
        )
        self.staff_role = Role.objects.create(
            name="QA Staff",
            matrix={
                "Dashboard": {"View": True},
                "Attendance": {"View": True, "Create": True},
                "Employees": {"View": True, "Create": True, "Edit": True},
            },
        )
        self.admin_user = User.objects.create_user(
            email="qa.admin@zamirzac.com",
            name="QA Admin",
            password="StrongPassword99!",
            role=self.admin_role,
            branch=self.branch,
        )
        self.staff_user = User.objects.create_user(
            email="qa.staff@zamirzac.com",
            name="QA Staff",
            password="StrongPassword99!",
            role=self.staff_role,
            branch=self.branch,
        )
        self.superuser = User.objects.create_superuser(
            email="qa.super@zamirzac.com",
            name="QA Super",
            password="StrongPassword99!",
        )

    def test_change_password_enforces_validators_and_types(self):
        self.client.force_authenticate(user=self.staff_user)

        # Common / numeric password rejected
        res_weak = self.client.post(
            "/api/v1/auth/change-password/",
            {"current_password": "StrongPassword99!", "new_password": "12345678"},
            format="json",
        )
        assert res_weak.status_code == status.HTTP_400_BAD_REQUEST

        # Non-string password rejected cleanly (no 500)
        res_type = self.client.post(
            "/api/v1/auth/change-password/",
            {"current_password": "StrongPassword99!", "new_password": 123456789},
            format="json",
        )
        assert res_type.status_code == status.HTTP_400_BAD_REQUEST

        # Same password rejected
        res_same = self.client.post(
            "/api/v1/auth/change-password/",
            {"current_password": "StrongPassword99!", "new_password": "StrongPassword99!"},
            format="json",
        )
        assert res_same.status_code == status.HTTP_400_BAD_REQUEST

    def test_auth_me_patch_validates_fields(self):
        self.client.force_authenticate(user=self.staff_user)
        res_empty = self.client.patch("/api/v1/auth/me/", {"name": ""}, format="json")
        assert res_empty.status_code == status.HTTP_400_BAD_REQUEST

        res_long_phone = self.client.patch("/api/v1/auth/me/", {"phone": "1" * 40}, format="json")
        assert res_long_phone.status_code == status.HTTP_400_BAD_REQUEST

    def test_non_superuser_cannot_escalate_is_staff_or_edit_superuser(self):
        self.client.force_authenticate(user=self.admin_user)

        # Cannot promote a regular user to is_staff=True
        res_staff = self.client.patch(
            f"/api/v1/users/{self.staff_user.id}/",
            {"is_staff": True},
            format="json",
        )
        assert res_staff.status_code == status.HTTP_403_FORBIDDEN

        # Cannot modify or delete a superuser
        res_super_edit = self.client.patch(
            f"/api/v1/users/{self.superuser.id}/",
            {"is_active": False},
            format="json",
        )
        assert res_super_edit.status_code == status.HTTP_403_FORBIDDEN

        # Unknown role string raises 400 instead of silently dropping role
        res_bad_role = self.client.post(
            "/api/v1/users/",
            {"email": "newqa@zamirzac.com", "name": "New QA", "role": "NonExistentRoleXYZ"},
            format="json",
        )
        assert res_bad_role.status_code == status.HTTP_400_BAD_REQUEST

    def test_login_throttling_enforced(self, monkeypatch):
        from django.core.cache import cache
        from rest_framework.throttling import ScopedRateThrottle
        from apps.core.views import CustomTokenObtainPairView

        cache.clear()
        anon = APIClient()
        monkeypatch.setattr(ScopedRateThrottle, "THROTTLE_RATES", {"auth": "2/min"})
        r1 = anon.post("/api/v1/auth/login/", {"email": "nobody@x.com", "password": "bad"}, format="json")
        r2 = anon.post("/api/v1/auth/login/", {"email": "nobody@x.com", "password": "bad"}, format="json")
        r3 = anon.post("/api/v1/auth/login/", {"email": "nobody@x.com", "password": "bad"}, format="json")
        assert CustomTokenObtainPairView.throttle_scope == "auth"
        assert r1.status_code == status.HTTP_401_UNAUTHORIZED
        assert r2.status_code == status.HTTP_401_UNAUTHORIZED
        assert r3.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        cache.clear()

    def test_audit_log_rbac_and_notifications_isolation(self):
        AuditLog.objects.create(user=self.admin_user, user_name="QA Admin", action="Login", module="Auth")
        broadcast = Notification.objects.create(user=None, category="System", title="Global Broadcast", body="All staff")
        personal = Notification.objects.create(user=self.staff_user, category="System", title="Staff Only", body="Hi")

        # Staff without Settings/Reports cannot read AuditLog
        self.client.force_authenticate(user=self.staff_user)
        assert self.client.get("/api/v1/activity/").status_code == status.HTTP_403_FORBIDDEN

        # Staff cannot POST or DELETE notifications
        assert self.client.post("/api/v1/notifications/", {"title": "Spoof"}, format="json").status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        assert self.client.delete(f"/api/v1/notifications/{broadcast.id}/").status_code == status.HTTP_405_METHOD_NOT_ALLOWED

        # clear-all removes personal notification but preserves global broadcast
        res_clear = self.client.post("/api/v1/notifications/clear-all/")
        assert res_clear.status_code == status.HTTP_200_OK
        assert not Notification.objects.filter(id=personal.id).exists()
        assert Notification.objects.filter(id=broadcast.id).exists()

        # Admin can read AuditLog
        self.client.force_authenticate(user=self.admin_user)
        assert self.client.get("/api/v1/activity/").status_code == status.HTTP_200_OK

    def test_settings_rejects_non_dict_and_invalid_test_email(self):
        self.client.force_authenticate(user=self.admin_user)
        res_bad_type = self.client.put("/api/v1/settings/sales/", {"data": ["not", "a", "dict"]}, format="json")
        assert res_bad_type.status_code == status.HTTP_400_BAD_REQUEST

        res_bad_email = self.client.post("/api/v1/settings/test-email/", {"recipient": "not-an-email"}, format="json")
        assert res_bad_email.status_code == status.HTTP_400_BAD_REQUEST

    def test_sales_and_purchase_line_validation_and_immutability(self):
        self.client.force_authenticate(user=self.admin_user)
        cat = Category.objects.create(name="QA Cat", slug="qa-cat")
        uom = UnitOfMeasure.objects.create(code="PCS", name="Pieces")
        item = Item.objects.create(code="QA-ITEM-1", name="QA Card", item_type="Finished Good", category=cat, uom=uom)
        cust = Customer.objects.create(code="CUST-QA-1", name="QA Customer", address="123 MG Road, Calicut", state_code="32")
        sup = Supplier.objects.create(code="SUP-QA-1", name="QA Supplier", state_code="32")

        # Negative quantity rejected on PurchaseBill and SalesInvoice
        res_neg_bill = self.client.post(
            "/api/v1/purchases/bills/",
            {"supplier": sup.id, "bill_date": "2026-10-12", "lines": [{"item": item.id, "quantity": "-5", "unit_price": "10", "tax_rate": "18"}]},
            format="json",
        )
        assert res_neg_bill.status_code == status.HTTP_400_BAD_REQUEST

        res_neg_inv = self.client.post(
            "/api/v1/sales/invoices/",
            {"customer": cust.id, "invoice_date": "2026-10-12", "lines": [{"item": item.id, "quantity": "0", "unit_price": "10", "tax_rate": "18"}]},
            format="json",
        )
        assert res_neg_inv.status_code == status.HTTP_400_BAD_REQUEST

        # SalesInvoice customer_address uses customer.address
        res_inv = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": cust.id,
                "branch": self.branch.id,
                "invoice_date": "2026-10-12",
                "status": "Pending",
                "lines": [{"item": item.id, "quantity": "2", "unit_price": "100", "tax_rate": "18"}],
            },
            format="json",
        )
        assert res_inv.status_code == status.HTTP_201_CREATED
        assert res_inv.data["customer_address"] == "123 MG Road, Calicut"

        # Posted/GL-backed SalesInvoice lines cannot be modified
        inv_id = res_inv.data["id"]
        assert JournalEntry.objects.filter(source_document_type="SalesInvoice", source_document_id=inv_id).exists()
        res_edit_lines = self.client.patch(
            f"/api/v1/sales/invoices/{inv_id}/",
            {"lines": [{"item": item.id, "quantity": "99", "unit_price": "1", "tax_rate": "0"}]},
            format="json",
        )
        assert res_edit_lines.status_code == status.HTTP_400_BAD_REQUEST

        # Patching Draft PurchaseBill to stage=Posted runs stock & GL posting
        res_draft_bill = self.client.post(
            "/api/v1/purchases/bills/",
            {
                "supplier": sup.id,
                "branch": self.branch.id,
                "bill_date": "2026-10-12",
                "stage": "Draft",
                "lines": [{"item": item.id, "quantity": "15", "unit_price": "50", "tax_rate": "18"}],
            },
            format="json",
        )
        assert res_draft_bill.status_code == status.HTTP_201_CREATED
        bill_id = res_draft_bill.data["id"]
        res_post_patch = self.client.patch(f"/api/v1/purchases/bills/{bill_id}/", {"stage": "Posted"}, format="json")
        assert res_post_patch.status_code == status.HTTP_200_OK
        assert res_post_patch.data["stage"] == "Posted"
        assert WarehouseStock.objects.get(item=item, branch=self.branch).quantity == Decimal("13.0000")  # 15 received less 2 dispatched by the confirmed invoice
        assert JournalEntry.objects.filter(idempotency_key=f"PURCHASE-BILL-{bill_id}").exists()

        # Unknown Lead / FollowUp returns 404 (not 500)
        assert self.client.get("/api/v1/sales/leads/LD-NOPE/").status_code == status.HTTP_404_NOT_FOUND
        assert self.client.get("/api/v1/sales/follow-ups/FU-NOPE/").status_code == status.HTTP_404_NOT_FOUND

        # Quotation conversion cannot convert twice
        qt = Quotation.objects.create(code="QT-QA-1", customer=cust, branch=self.branch, quotation_date=date(2026, 10, 12), status="Accepted")
        r_conv1 = self.client.post(f"/api/v1/sales/quotations/{qt.id}/convert/")
        assert r_conv1.status_code == status.HTTP_201_CREATED
        r_conv2 = self.client.post(f"/api/v1/sales/quotations/{qt.id}/convert/")
        assert r_conv2.status_code == status.HTTP_400_BAD_REQUEST

    def test_stock_movement_immutable_and_bad_query_params_safe(self):
        self.client.force_authenticate(user=self.admin_user)
        cat = Category.objects.create(name="QA Cat2", slug="qa-cat2")
        uom = UnitOfMeasure.objects.create(code="BOX", name="Box")
        item = Item.objects.create(code="QA-ITEM-2", name="QA Box", item_type="Raw Material", category=cat, uom=uom)
        mov = record_stock_movement(
            item=item, branch=self.branch, movement_type="Stock Adjustment",
            direction="IN", quantity=Decimal("10.00"), reference_document="ADJ-QA-1",
        )
        # Immutable ledger blocks PATCH/DELETE
        assert self.client.patch(f"/api/v1/catalog/movements/{mov.id}/", {"quantity": "999"}, format="json").status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        assert self.client.delete(f"/api/v1/catalog/movements/{mov.id}/").status_code == status.HTTP_405_METHOD_NOT_ALLOWED

        # Invalid query params do not cause 500
        assert self.client.get("/api/v1/catalog/movements/?date_from=not-a-date&date_to=bad").status_code == status.HTTP_200_OK
        assert self.client.get("/api/v1/catalog/items/?category=notanint").status_code == status.HTTP_200_OK
        assert self.client.get("/api/v1/finance/journal-entries/?date_from=bad&fiscal_year=abc").status_code == status.HTTP_200_OK
        assert self.client.get("/api/v1/purchases/orders/?supplier=abc").status_code == status.HTTP_200_OK
        assert self.client.get("/api/v1/sales/invoices/?customer=abc").status_code == status.HTTP_200_OK

    def test_hr_selfie_saved_no_password_leak_and_travel_claim_isolation(self):
        dept = Department.objects.create(code="QA-DEP", name="QA Dept")
        desig = Designation.objects.create(code="QA-DES", title="QA Exec", department=dept)
        emp_staff = Employee.objects.create(
            code="EMP-QA-1", name="QA Staff", email="qa.staff@zamirzac.com",
            department=dept, designation=desig, status="Active",
        )
        emp_other = Employee.objects.create(
            code="EMP-QA-2", name="Other Emp", email="other@zamirzac.com",
            department=dept, designation=desig, status="Active",
        )

        # 1. Selfie actually saved on attendance check-in
        self.client.force_authenticate(user=self.staff_user)
        sample_selfie = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        res_punch = self.client.post(
            "/api/v1/hr/attendance/punch/",
            {"latitude": 11.2588, "longitude": 75.7804, "selfie": sample_selfie},
            format="json",
        )
        assert res_punch.status_code == status.HTTP_200_OK
        rec = AttendanceRecord.objects.get(employee=emp_staff)
        assert bool(rec.selfie) is True

        # 2. Travel claim scoped to own employee & blocks self-approval
        own_claim = TravelClaim.objects.create(
            code="TRV-QA-1", employee=emp_staff, from_location="A", to_location="B", allowance=Decimal("100.00"), status="Submitted"
        )
        TravelClaim.objects.create(
            code="TRV-QA-2", employee=emp_other, from_location="C", to_location="D", allowance=Decimal("200.00"), status="Submitted"
        )
        list_res = self.client.get("/api/v1/hr/travel-claims/")
        assert list_res.status_code == status.HTTP_200_OK
        codes = [c["code"] for c in list_res.data["results"]]
        assert "TRV-QA-1" in codes
        assert "TRV-QA-2" not in codes

        assert self.client.post(f"/api/v1/hr/travel-claims/{own_claim.code}/approve/").status_code == status.HTTP_403_FORBIDDEN

        # 3. Appeal without employee profile fails cleanly instead of attaching to another employee
        no_emp_user = User.objects.create_user(
            email="orphan@zamirzac.com", name="Orphan", password="Password123!", role=self.staff_role, branch=self.branch
        )
        self.client.force_authenticate(user=no_emp_user)
        res_orphan_appeal = self.client.post(
            "/api/v1/hr/appeals/",
            {"punch_type": "Check-in", "place": "Field", "reason": "Client visit"},
            format="json",
        )
        assert res_orphan_appeal.status_code == status.HTTP_400_BAD_REQUEST

        # 4. resend-welcome never leaks password in response
        self.client.force_authenticate(user=self.admin_user)
        res_welcome = self.client.post(f"/api/v1/hr/employees/{emp_other.code}/resend-welcome/")
        assert res_welcome.status_code == status.HTTP_200_OK
        assert "password" not in res_welcome.data

        # 5. Payroll generate_monthly with two month name variants for same month does not crash
        r_pay1 = self.client.post("/api/v1/hr/payroll-runs/generate_monthly/", {"month": "Oct 2026"}, format="json")
        r_pay2 = self.client.post("/api/v1/hr/payroll-runs/generate_monthly/", {"month": "October 2026"}, format="json")
        assert r_pay1.status_code == status.HTTP_200_OK
        assert r_pay2.status_code == status.HTTP_200_OK

    def test_csv_formula_injection_sanitized(self):
        # 1. GSTR-1 CSV sanitization (credit note negative taxable + formula text)
        csv_text = generate_gstr1_csv([
            {
                "code": "CN-1",
                "party": '=HYPERLINK("x")',
                "gstin": "32AABCU9603R1ZM",
                "date": "2026-10-12",
                "taxable": Decimal("-100.00"),
                "cgst": Decimal("-9.00"),
                "sgst": Decimal("-9.00"),
                "igst": Decimal("0.00"),
                "total_tax": Decimal("-18.00"),
                "total_amount": Decimal("-118.00"),
            }
        ])
        assert "'=HYPERLINK" in csv_text
        assert ",-100.00,-9.00,-9.00,0.00,-18.00,-118.00" in csv_text
        assert "'-100.00" not in csv_text

        # 1b. GSTR-3B CSV keeps negative numeric values unprefixed
        gstr3b_csv = generate_gstr3b_csv({
            "outward": {
                "taxable": Decimal("-100.00"),
                "cgst": Decimal("-9.00"),
                "sgst": Decimal("-9.00"),
                "igst": Decimal("0.00"),
                "tax": Decimal("-18.00"),
            },
            "inward": {
                "taxable": Decimal("0.00"),
                "cgst": Decimal("0.00"),
                "sgst": Decimal("0.00"),
                "igst": Decimal("0.00"),
                "tax": Decimal("0.00"),
            },
            "net_tax_payable": Decimal("0.00"),
        })
        assert ",-100.00,-9.00,-9.00,0.00,-18.00" in gstr3b_csv
        assert "'-100.00" not in gstr3b_csv

        # 2. PaymentBatch bank export CSV sanitization + numeric amount preservation
        self.client.force_authenticate(user=self.admin_user)
        gl_bank = Account.objects.create(code="1010-QA", name="QA Bank GL", account_type="Assets")
        bank = BankAccount.objects.create(
            name="QA Bank", bank_name="HDFC", account_number="1234567890", ifsc_code="HDFC0000123", gl_account=gl_bank
        )
        sup = Supplier.objects.create(code="SUP-CSV", name="CSV Supplier")
        SupplierBankAccount.objects.create(
            supplier=sup,
            beneficiary_name="=HYPERLINK(\"http://evil\",\"Click\")",
            account_number="9988776655",
            ifsc_code="HDFC0000123",
            bank_name="HDFC",
            is_primary=True,
            verification_status="Verified",
        )
        bill = PurchaseBill.objects.create(
            code="BILL-CSV-1",
            supplier=sup,
            bill_date=date(2026, 10, 12),
            stage="Posted",
            total_amount=Decimal("500.00"),
            balance_amount=Decimal("500.00"),
        )
        batch = PaymentBatch.objects.create(
            batch_number="PB-QA-001", company_bank_account=bank, created_by=self.staff_user
        )
        allocate_bills_to_batch(batch, [bill.id], user=self.staff_user)
        submit_batch_for_approval(batch.id, user=self.staff_user)
        approve_payment_batch(batch.id, user=self.admin_user)

        resp = self.client.get(f"/api/v1/finance/payment-batches/{batch.id}/download-file/")
        assert resp.status_code == status.HTTP_200_OK
        body = resp.content.decode("utf-8")
        assert "'=HYPERLINK" in body

        # Direct real writer check for negative amount string passed via export payload
        from apps.finance.views import PaymentBatchViewSet

        csv_resp = PaymentBatchViewSet()._build_bank_csv_response(
            batch,
            [
                {
                    "instruction_reference": "REF-NEG-1",
                    "beneficiary_name": '=HYPERLINK("x")',
                    "account_number": "9988776655",
                    "ifsc_code": "HDFC0000123",
                    "amount": "-250.00",
                    "payment_method": "NEFT",
                    "purchase_bill_code": "BILL-CSV-1",
                }
            ],
            self.admin_user,
        )
        neg_body = csv_resp.content.decode("utf-8")
        assert "'=HYPERLINK" in neg_body
        assert ",-250.00,NEFT," in neg_body
        assert "'-250.00" not in neg_body

    def test_auth_login_throttled_returns_400_and_401_and_cache_fallback_works(self):
        from config.settings.base import build_cache_config

        cfg = build_cache_config("redis://127.0.0.1:6379/2", force_locmem=True)
        assert cfg["default"]["BACKEND"].endswith("locmem.LocMemCache")

        res_empty = self.client.post("/api/v1/auth/login/", {}, format="json")
        assert res_empty.status_code == status.HTTP_400_BAD_REQUEST

        res_bad = self.client.post(
            "/api/v1/auth/login/",
            {"email": "nonexistent@zamirzac.com", "password": "wrong-password"},
            format="json",
        )
        assert res_bad.status_code == status.HTTP_401_UNAUTHORIZED
