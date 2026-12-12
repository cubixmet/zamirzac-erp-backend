from datetime import date
from decimal import Decimal
import pytest
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Branch, Role, User
from apps.core.non_gst import issue_tokens_for_user
from apps.finance.models import JournalEntry
from apps.parties.models import Customer
from apps.sales.models import Quotation, SalesInvoice, SalesInvoiceLine, SalesOrder, SalesReturn


@pytest.mark.django_db
class TestSalesHardening:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.client = APIClient()
        role = Role.objects.create(
            name="Sales Security Officer",
            matrix={
                "Sales": {"View": True, "Create": True, "Edit": True, "Delete": True},
                "Quotations": {"View": True, "Create": True, "Edit": True, "Delete": True},
                "CRM": {"View": True, "Create": True, "Edit": True, "Delete": True},
            },
        )
        self.user = User.objects.create_user(
            email="sales_sec@zamirzac.com",
            name="Sales Sec",
            password="Password123!",
            role=role,
        )
        self.superuser = User.objects.create_user(
            email="sales_super@zamirzac.com",
            name="Sales Super",
            password="Password123!",
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_authenticate(user=self.user)

        self.branch = Branch.objects.create(
            code="BR-SSEC", name="Kochi Main", branch_type="HQ", state_code="32", is_active=True
        )
        self.customer = Customer.objects.create(
            code="CUS-SSEC-1",
            name="St. Jude School",
            address="42 MG Road, Ernakulam",
            state="Kerala",
            state_code="32",
        )
        self.customer_other = Customer.objects.create(
            code="CUS-SSEC-2",
            name="Other School",
            address="99 Hill Road, Calicut",
            state="Kerala",
            state_code="32",
        )
        cat = Category.objects.create(name="Cards", slug="cards-ssec")
        uom = UnitOfMeasure.objects.create(code="PCS", name="Pieces")
        self.item_a = Item.objects.create(
            code="ITM-SSEC-1",
            name="PVC ID Card",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("100.00"),
            default_tax_rate=Decimal("18.00"),
        )
        self.item_b = Item.objects.create(
            code="ITM-SSEC-2",
            name="Satin Lanyard",
            item_type="Finished Good",
            category=cat,
            uom=uom,
            selling_price=Decimal("40.00"),
            default_tax_rate=Decimal("12.00"),
        )

    def test_frontend_payloads_gst_discounts_roundoff_and_non_gst(self):
        # 1. Normal GST invoice with multiple GST rates (frontend NewInvoice payload shape)
        res_gst = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": self.customer.id,
                "branch": self.branch.id,
                "invoice_date": "2026-10-12",
                "due_date": "2026-11-11",
                "customer_po_ref": "PO-998",
                "notes": "Multi-rate order",
                "status": "Pending",
                "received_amount": 0,
                "is_non_gst": False,
                "lines": [
                    {
                        "item": self.item_a.id,
                        "description": "PVC ID Card",
                        "quantity": 2,
                        "unit_price": 100,
                        "discount_percentage": 0,
                        "tax_rate": 18,
                    },
                    {
                        "item": self.item_b.id,
                        "description": "Satin Lanyard",
                        "quantity": 5,
                        "unit_price": 40,
                        "discount_percentage": 0,
                        "tax_rate": 12,
                    },
                ],
            },
            format="json",
        )
        assert res_gst.status_code == status.HTTP_201_CREATED
        d_gst = res_gst.json()
        assert d_gst["customer_address"] == "42 MG Road, Ernakulam"
        # 200*1.18 (236) + 200*1.12 (224) = 460.00
        assert Decimal(d_gst["total_amount"]) == Decimal("460.00")

        # 2. Discounted invoice with fractional GST & discount
        res_disc = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": self.customer.id,
                "branch": self.branch.id,
                "invoice_date": "2026-10-12",
                "status": "Pending",
                "received_amount": 0,
                "is_non_gst": False,
                "lines": [
                    {
                        "item": self.item_a.id,
                        "description": "Discounted cards",
                        "quantity": 3,
                        "unit_price": 99.5,
                        "discount_percentage": 10,
                        "tax_rate": 5,
                    }
                ],
            },
            format="json",
        )
        assert res_disc.status_code == status.HTTP_201_CREATED
        assert Decimal(res_disc.json()["discount_amount"]) == Decimal("29.85")

        # 3. Indian round-off (nearest rupee Math.round from frontend: 96 * 1.12 = 107.52 -> 108)
        res_round_auto = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": self.customer.id,
                "branch": self.branch.id,
                "invoice_date": "2026-10-12",
                "status": "Paid",
                "received_amount": 108,
                "is_non_gst": False,
                "lines": [
                    {
                        "item": self.item_b.id,
                        "description": "Rounded cash sale",
                        "quantity": 1,
                        "unit_price": 96,
                        "discount_percentage": 0,
                        "tax_rate": 12,
                    }
                ],
            },
            format="json",
        )
        assert res_round_auto.status_code == status.HTTP_201_CREATED
        assert Decimal(res_round_auto.json()["total_amount"]) == Decimal("108.00")
        assert Decimal(res_round_auto.json()["received_amount"]) == Decimal("108.00")
        assert Decimal(res_round_auto.json()["balance_amount"]) == Decimal("0.00")
        assert res_round_auto.json()["status"] == "Paid"
        assert res_round_auto.json()["total_amount"] == "108.00"
        assert res_round_auto.json()["round_off_amount"] == "0.48"

        # GL posting reflects rounded total: 108.00 DR Debtors, 96.00 CR Sales, 11.52 CR GST, 0.48 CR Round Off
        je = JournalEntry.objects.get(
            source_document_type="SalesInvoice",
            source_document_id=res_round_auto.json()["id"],
        )
        je_lines = list(je.lines.select_related("account").all())
        total_debit = sum((line.debit_amount for line in je_lines), Decimal("0.00"))
        total_credit = sum((line.credit_amount for line in je_lines), Decimal("0.00"))
        assert total_debit == total_credit == Decimal("108.00")
        assert je.lines.get(account__code="5290").credit_amount == Decimal("0.48")

        # 4. Explicit round_off strictly < 1.00 passes; >= 1.00 (including exact 1.00) or > 1.00 fails 400
        # Also verify CustomerPayment of 108.00 zeroes Debtors (1130) & negative round-off debits Round Off (5290)
        res_round_pending = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": self.customer.id,
                "branch": self.branch.id,
                "invoice_date": "2026-10-12",
                "status": "Pending",
                "received_amount": 0,
                "round_off": "0.48",
                "is_non_gst": False,
                "lines": [
                    {
                        "item": self.item_b.id,
                        "description": "Explicit round off",
                        "quantity": 1,
                        "unit_price": 96,
                        "discount_percentage": 0,
                        "tax_rate": 12,
                    }
                ],
            },
            format="json",
        )
        assert res_round_pending.status_code == status.HTTP_201_CREATED
        assert res_round_pending.json()["total_amount"] == "108.00"
        inv_pending_id = res_round_pending.json()["id"]
        res_pay_round = self.client.post(
            "/api/v1/sales/payments/",
            {
                "customer": self.customer.id,
                "invoice": inv_pending_id,
                "payment_date": "2026-10-12",
                "amount": "108.00",
                "payment_mode": "UPI",
                "status": "Cleared",
            },
            format="json",
        )
        assert res_pay_round.status_code == status.HTTP_201_CREATED
        inv_je = JournalEntry.objects.get(source_document_type="SalesInvoice", source_document_id=inv_pending_id)
        pay_je = JournalEntry.objects.get(source_document_type="CustomerPayment", source_document_id=res_pay_round.json()["id"])
        inv_dr_debtors = inv_je.lines.get(account__code="1130").debit_amount
        pay_cr_debtors = pay_je.lines.get(account__code="1130").credit_amount
        assert inv_dr_debtors - pay_cr_debtors == Decimal("0.00")

        res_neg_round = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": self.customer.id,
                "branch": self.branch.id,
                "invoice_date": "2026-10-12",
                "status": "Pending",
                "received_amount": 0,
                "round_off": "-0.52",
                "is_non_gst": False,
                "lines": [
                    {
                        "item": self.item_b.id,
                        "description": "Negative round off",
                        "quantity": 1,
                        "unit_price": 96,
                        "discount_percentage": 0,
                        "tax_rate": 12,
                    }
                ],
            },
            format="json",
        )
        assert res_neg_round.status_code == status.HTTP_201_CREATED
        assert res_neg_round.json()["total_amount"] == "107.00"
        neg_je = JournalEntry.objects.get(source_document_type="SalesInvoice", source_document_id=res_neg_round.json()["id"])
        assert neg_je.lines.get(account__code="5290").debit_amount == Decimal("0.52")
        assert sum((line.debit_amount for line in neg_je.lines.all()), Decimal("0.00")) == sum(
            (line.credit_amount for line in neg_je.lines.all()), Decimal("0.00")
        )

        res_bad_round = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": self.customer.id,
                "invoice_date": "2026-10-12",
                "round_off": "2.50",
                "lines": [{"item": self.item_b.id, "quantity": 1, "unit_price": 96, "tax_rate": 12}],
            },
            format="json",
        )
        assert res_bad_round.status_code == status.HTTP_400_BAD_REQUEST

        res_exact_one = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": self.customer.id,
                "branch": self.branch.id,
                "invoice_date": "2026-10-12",
                "round_off": "1.00",
                "lines": [{"item": self.item_b.id, "quantity": 1, "unit_price": 96, "tax_rate": 12}],
            },
            format="json",
        )
        assert res_exact_one.status_code == status.HTTP_400_BAD_REQUEST

        # 5. Non-GST frontend payload shape (is_non_gst=True, tax_rate=0) succeeds when Non-GST token active
        tokens = issue_tokens_for_user(self.superuser, non_gst_mode=True)
        ng_client = APIClient()
        ng_client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        res_ng = ng_client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": self.customer.id,
                "invoice_date": "2026-10-12",
                "due_date": "2026-11-11",
                "status": "Pending",
                "received_amount": 0,
                "is_non_gst": True,
                "lines": [
                    {
                        "item": self.item_a.id,
                        "description": "Non-GST cards",
                        "quantity": 4,
                        "unit_price": 50,
                        "discount_percentage": 0,
                        "tax_rate": 0,
                    }
                ],
            },
            format="json",
        )
        assert res_ng.status_code == status.HTTP_201_CREATED
        assert res_ng.json()["is_non_gst"] is True
        assert Decimal(res_ng.json()["tax_amount"]) == Decimal("0.00")

    def test_line_validation_and_posted_or_paid_immutability(self):
        # Line validation rejects negative price, >100% discount, >100% tax, and forged line_total
        for bad_line in (
            {"item": self.item_a.id, "quantity": "0", "unit_price": "10", "tax_rate": "18"},
            {"item": self.item_a.id, "quantity": "2", "unit_price": "-5", "tax_rate": "18"},
            {"item": self.item_a.id, "quantity": "2", "unit_price": "10", "discount_percentage": "120", "tax_rate": "18"},
            {"item": self.item_a.id, "quantity": "2", "unit_price": "10", "tax_rate": "150"},
            {"item": self.item_a.id, "quantity": "2", "unit_price": "100", "tax_rate": "18", "line_total": "50.00"},
        ):
            r = self.client.post(
                "/api/v1/sales/invoices/",
                {"customer": self.customer.id, "invoice_date": "2026-10-12", "lines": [bad_line]},
                format="json",
            )
            assert r.status_code == status.HTTP_400_BAD_REQUEST

        # Paid invoice (even without GL entry) blocks line edits with Credit Note / Sales Return guidance
        paid_inv = SalesInvoice.objects.create(
            code="INV-PAID-LOCK",
            customer=self.customer,
            branch=self.branch,
            invoice_date=date(2026, 10, 12),
            status="Paid",
            total_amount=Decimal("200.00"),
            received_amount=Decimal("200.00"),
            balance_amount=Decimal("0.00"),
        )
        res_paid_patch = self.client.patch(
            f"/api/v1/sales/invoices/{paid_inv.id}/",
            {"lines": [{"item": self.item_a.id, "quantity": "1", "unit_price": "10", "tax_rate": "0"}]},
            format="json",
        )
        assert res_paid_patch.status_code == status.HTTP_400_BAD_REQUEST
        msg = str(res_paid_patch.json()).lower()
        assert "credit note" in msg or "sales return" in msg

        # Verify Quotation, SalesOrder, and SalesReturn do NOT suffer from copy-paste JournalEntry check
        qt = Quotation.objects.create(
            code="QT-NO-BUG", customer=self.customer, branch=self.branch, quotation_date=date(2026, 10, 12), status="Draft"
        )
        so = SalesOrder.objects.create(
            code="SO-NO-BUG", customer=self.customer, branch=self.branch, order_date=date(2026, 10, 12)
        )
        sr = SalesReturn.objects.create(
            code="SR-NO-BUG", invoice=paid_inv, return_date=date(2026, 10, 13), status="Pending"
        )
        # Create dummy JournalEntry claiming source_document_id equal to qt.id/so.id/sr.id
        from apps.finance.services import get_or_create_financial_period
        fy, period = get_or_create_financial_period(date(2026, 10, 12), self.branch)
        for doc_id_val, suffix in ((qt.id, "Q"), (so.id, "O"), (sr.id, "R")):
            if not JournalEntry.objects.filter(source_document_type="SalesInvoice", source_document_id=doc_id_val).exists():
                JournalEntry.objects.create(
                    entry_number=f"JE-CP-{suffix}",
                    date=date(2026, 10, 12),
                    fiscal_year=fy,
                    accounting_period=period,
                    source_document_type="SalesInvoice",
                    source_document_id=doc_id_val,
                    idempotency_key=f"COPY-BUG-{suffix}-{doc_id_val}",
                    status="Posted",
                )
        res_qt_patch = self.client.patch(
            f"/api/v1/sales/quotations/{qt.id}/",
            {"lines": [{"item": self.item_a.id, "quantity": "2", "unit_price": "100", "tax_rate": "18"}]},
            format="json",
        )
        assert res_qt_patch.status_code == status.HTTP_200_OK

        res_so_patch = self.client.patch(
            f"/api/v1/sales/orders/{so.id}/",
            {"lines": [{"item": self.item_a.id, "quantity": "2", "unit_price": "100", "tax_rate": "18"}]},
            format="json",
        )
        assert res_so_patch.status_code == status.HTTP_200_OK

        # Create a line on paid_inv so SalesReturn lines validation & update can also be tested
        SalesInvoiceLine.objects.create(
            invoice=paid_inv, item=self.item_a, quantity=Decimal("5.0000"), unit_price=Decimal("40.00")
        )
        res_sr_patch = self.client.patch(
            f"/api/v1/sales/returns/{sr.id}/",
            {"notes": "Safe update", "lines": [{"item": self.item_a.id, "quantity": "2", "unit_price": "40", "tax_rate": "18"}]},
            format="json",
        )
        assert res_sr_patch.status_code == status.HTTP_200_OK

    def test_customer_payment_advance_vs_allocation_overpayment_and_locking(self):
        # 1. Advance / unallocated customer credit (invoice=None) succeeds cleanly
        res_adv = self.client.post(
            "/api/v1/sales/payments/",
            {
                "customer": self.customer.id,
                "payment_date": "2026-10-12",
                "amount": "25000.00",
                "payment_mode": "NEFT",
                "status": "Cleared",
            },
            format="json",
        )
        assert res_adv.status_code == status.HTTP_201_CREATED

        # 2. Invoice allocation exceeding outstanding balance returns 400 (even after partial receipt)
        inv = SalesInvoice.objects.create(
            code="INV-PAY-CHK",
            customer=self.customer,
            branch=self.branch,
            invoice_date=date(2026, 10, 12),
            status="Pending",
            total_amount=Decimal("1000.00"),
            received_amount=Decimal("0.00"),
            balance_amount=Decimal("1000.00"),
        )
        r_p1 = self.client.post(
            "/api/v1/sales/payments/",
            {"customer": self.customer.id, "invoice": inv.id, "payment_date": "2026-10-12", "amount": "700.00", "status": "Cleared"},
            format="json",
        )
        assert r_p1.status_code == status.HTTP_201_CREATED
        r_p2 = self.client.post(
            "/api/v1/sales/payments/",
            {"customer": self.customer.id, "invoice": inv.id, "payment_date": "2026-10-12", "amount": "400.00", "status": "Cleared"},
            format="json",
        )
        assert r_p2.status_code == status.HTTP_400_BAD_REQUEST

        # 3. Payment allocated to a different customer's invoice is rejected
        r_mismatch = self.client.post(
            "/api/v1/sales/payments/",
            {"customer": self.customer_other.id, "invoice": inv.id, "payment_date": "2026-10-12", "amount": "100.00", "status": "Cleared"},
            format="json",
        )
        assert r_mismatch.status_code == status.HTTP_400_BAD_REQUEST

        # 4. Zero and negative amounts are rejected
        for bad_amt in ("0.00", "-50.00"):
            r_bad = self.client.post(
                "/api/v1/sales/payments/",
                {"customer": self.customer.id, "invoice": inv.id, "payment_date": "2026-10-12", "amount": bad_amt, "status": "Cleared"},
                format="json",
            )
            assert r_bad.status_code == status.HTTP_400_BAD_REQUEST

    def test_customer_payment_edit_excludes_own_previous_and_delete_resyncs_or_blocks_gl(self):
        from unittest.mock import patch

        inv = SalesInvoice.objects.create(
            code="INV-PAY-EDIT",
            customer=self.customer,
            branch=self.branch,
            invoice_date=date(2026, 10, 12),
            status="Pending",
            total_amount=Decimal("1000.00"),
            received_amount=Decimal("0.00"),
            balance_amount=Decimal("1000.00"),
        )

        # Create unposted payments (simulate GL deferral so we can verify edit & delete sync behavior)
        with patch("apps.sales.views.post_customer_payment_to_gl", side_effect=RuntimeError("deferred")):
            r1 = self.client.post(
                "/api/v1/sales/payments/",
                {"customer": self.customer.id, "invoice": inv.id, "payment_date": "2026-10-12", "amount": "300.00", "status": "Cleared"},
                format="json",
            )
            r2 = self.client.post(
                "/api/v1/sales/payments/",
                {"customer": self.customer.id, "invoice": inv.id, "payment_date": "2026-10-12", "amount": "400.00", "status": "Cleared"},
                format="json",
            )
        assert r1.status_code == status.HTTP_201_CREATED
        assert r2.status_code == status.HTTP_201_CREATED
        inv.refresh_from_db()
        assert inv.received_amount == Decimal("700.00")
        assert inv.balance_amount == Decimal("300.00")
        assert inv.status == "Partial"

        p2_id = r2.json()["id"]

        # Editing p2 from 400 -> 700 must exclude p2's own 400 (remaining excluding p2 is 700), so 700 succeeds & marks Paid!
        with patch("apps.sales.views.post_customer_payment_to_gl", side_effect=RuntimeError("deferred")):
            r_edit_ok = self.client.patch(
                f"/api/v1/sales/payments/{p2_id}/",
                {"amount": "700.00"},
                format="json",
            )
            assert r_edit_ok.status_code == status.HTTP_200_OK
            inv.refresh_from_db()
            assert inv.received_amount == Decimal("1000.00")
            assert inv.balance_amount == Decimal("0.00")
            assert inv.status == "Paid"

            # Editing p2 above remaining capacity (800 > 700) is rejected with 400
            r_edit_over = self.client.patch(
                f"/api/v1/sales/payments/{p2_id}/",
                {"amount": "800.00"},
                format="json",
            )
            assert r_edit_over.status_code == status.HTTP_400_BAD_REQUEST

            # Editing p2 to zero or negative is rejected
            for bad_amt in ("0.00", "-10.00"):
                r_edit_bad = self.client.patch(
                    f"/api/v1/sales/payments/{p2_id}/",
                    {"amount": bad_amt},
                    format="json",
                )
                assert r_edit_bad.status_code == status.HTTP_400_BAD_REQUEST

        # Deleting unposted p2 reverses its 700.00 contribution and reverts invoice status back to Partial
        r_del = self.client.delete(f"/api/v1/sales/payments/{p2_id}/")
        assert r_del.status_code == status.HTTP_204_NO_CONTENT
        inv.refresh_from_db()
        assert inv.received_amount == Decimal("300.00")
        assert inv.balance_amount == Decimal("700.00")
        assert inv.status == "Partial"

        # Once a payment is posted to GL, financial edits and delete are both blocked with 400
        p1_id = r1.json()["id"]
        from apps.finance.services import get_or_create_financial_period
        fy, period = get_or_create_financial_period(date(2026, 10, 12), self.branch)
        JournalEntry.objects.create(
            entry_number="JE-PAY-LOCK",
            date=date(2026, 10, 12),
            fiscal_year=fy,
            accounting_period=period,
            source_document_type="CustomerPayment",
            source_document_id=p1_id,
            idempotency_key=f"CUST-PAY-{p1_id}",
            status="Posted",
        )
        assert self.client.patch(f"/api/v1/sales/payments/{p1_id}/", {"amount": "200.00"}, format="json").status_code == status.HTTP_400_BAD_REQUEST
        assert self.client.delete(f"/api/v1/sales/payments/{p1_id}/").status_code == status.HTTP_400_BAD_REQUEST

    def test_quotation_convert_locking_and_lead_followup_404_and_safe_params(self):
        from unittest.mock import patch

        qt = Quotation.objects.create(
            code="QT-LOCK-1", customer=self.customer, branch=self.branch, quotation_date=date(2026, 10, 12), status="Accepted"
        )
        orig_select_for_update = Quotation.objects.select_for_update
        with patch.object(Quotation.objects, "select_for_update", wraps=orig_select_for_update) as spy_lock:
            r1 = self.client.post(f"/api/v1/sales/quotations/{qt.id}/convert/")
            assert r1.status_code == status.HTTP_201_CREATED
            assert spy_lock.called

        r2 = self.client.post(f"/api/v1/sales/quotations/{qt.id}/convert/")
        assert r2.status_code == status.HTTP_400_BAD_REQUEST

        assert self.client.get("/api/v1/sales/leads/LD-NOPE/").status_code == status.HTTP_404_NOT_FOUND
        assert self.client.get("/api/v1/sales/follow-ups/FU-NOPE/").status_code == status.HTTP_404_NOT_FOUND

        for url in (
            "/api/v1/sales/quotations/?customer=abc",
            "/api/v1/sales/orders/?customer=abc",
            "/api/v1/sales/invoices/?customer=abc",
            "/api/v1/sales/returns/?invoice=abc",
            "/api/v1/sales/payments/?customer=abc&invoice=xyz",
            "/api/v1/sales/credit-notes/?customer=abc&invoice=xyz",
            "/api/v1/sales/attachments/?customer=abc&invoice=xyz",
        ):
            assert self.client.get(url).status_code == status.HTTP_200_OK

    def test_customer_payment_void_and_sales_invoice_void(self):
        inv_res = self.client.post(
            "/api/v1/sales/invoices/",
            {
                "customer": self.customer.id,
                "branch": self.branch.id,
                "invoice_date": "2026-10-12",
                "status": "Pending",
                "received_amount": 0,
                "is_non_gst": False,
                "lines": [
                    {"item": self.item_a.id, "quantity": 1, "unit_price": 1000, "tax_rate": 0}
                ],
            },
            format="json",
        )
        assert inv_res.status_code == status.HTTP_201_CREATED
        inv_id = inv_res.json()["id"]

        pay_res = self.client.post(
            "/api/v1/sales/payments/",
            {
                "customer": self.customer.id,
                "invoice": inv_id,
                "payment_date": "2026-10-12",
                "amount": "1000.00",
                "payment_mode": "NEFT",
                "status": "Cleared",
            },
            format="json",
        )
        assert pay_res.status_code == status.HTTP_201_CREATED
        pay_id = pay_res.json()["id"]

        # Cannot void invoice while receipt is still Cleared
        r_inv_void_early = self.client.post(f"/api/v1/sales/invoices/{inv_id}/void/", {}, format="json")
        assert r_inv_void_early.status_code == status.HTTP_400_BAD_REQUEST

        # Void customer payment -> reverses GL, reverts invoice to Pending with full balance
        r_pay_void = self.client.post(
            f"/api/v1/sales/payments/{pay_id}/void/",
            {"reason": "NEFT reversed"},
            format="json",
        )
        assert r_pay_void.status_code == status.HTTP_200_OK
        pay_je = JournalEntry.objects.get(source_document_type="CustomerPayment", source_document_id=pay_id)
        assert pay_je.is_reversed is True
        inv = SalesInvoice.objects.get(pk=inv_id)
        assert inv.received_amount == Decimal("0.00")
        assert inv.balance_amount == Decimal("1000.00")
        assert inv.status == "Pending"

        # Double void on payment rejected
        assert self.client.post(f"/api/v1/sales/payments/{pay_id}/void/").status_code == status.HTTP_400_BAD_REQUEST

        # Now void the invoice -> reverses Sales GL & marks Cancelled
        r_inv_void = self.client.post(
            f"/api/v1/sales/invoices/{inv_id}/void/",
            {"reason": "Cancelled order"},
            format="json",
        )
        assert r_inv_void.status_code == status.HTTP_200_OK
        inv_je = JournalEntry.objects.get(source_document_type="SalesInvoice", source_document_id=inv_id)
        assert inv_je.is_reversed is True
        inv.refresh_from_db()
        assert inv.status == "Cancelled"
        assert inv.balance_amount == Decimal("0.00")

        # Double void on invoice rejected
        assert self.client.post(f"/api/v1/sales/invoices/{inv_id}/void/").status_code == status.HTTP_400_BAD_REQUEST
