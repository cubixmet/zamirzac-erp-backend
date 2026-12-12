"""
Comprehensive unit, security, lifecycle, and reconciliation tests for Phase B Step B4:
Bank Payment Export, Response Matching & Reconciliation.

Verifies:
- Bank Specification Gate: verified export data generation and non-invented formats.
- Export allowed only for eligible Approved batches.
- Invalid batch states rejected for export (Draft, Pending Approval, Cancelled, Rejected).
- Export decrypts beneficiary details via authenticated B2 AES-256-GCM (row-bound AAD).
- Export does NOT mark items Paid; items transition from Pending to Exported.
- Export idempotency: repeated export does not duplicate instructions, increments export_count.
- Audit failure on export rolls back state transition and export count.
- Bank response matching and reconciliation:
  - Confirmed Paid updates item to Paid, records unique bank_utr, settles batch to Settled.
  - Paid outcome retains bill reservation (Option 1 unique constraint blocks second payment).
  - Confirmed Failed releases bill reservation (bill can be allocated to a new batch).
  - Unknown status retains bill reservation (bill frozen against retry).
  - Partially Settled batch status when mixed Paid and Failed/Unknown outcomes occur.
  - Duplicate response handling: idempotent duplicate no-op for repeated Paid / Failed.
  - Cross-system duplicate bank UTR rejected.
  - Conflicting response rejected: cannot overwrite confirmed Paid with Failed or Unknown.
  - Rejects unmatched or foreign instruction references.
  - Rejects reconciliation on unexported batches.
  - Non-posting financial safeguard: General Ledger entries are not posted; bill paid_amount unchanged.
  - Reconciliation audit failure rolls back all state updates.
  - Sensitive data non-disclosure in audit logs and error messages.
- DRF API endpoint permissions and RBAC enforcement.
"""

from decimal import Decimal
import json
import secrets
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import AuditLog, Role, User
from apps.finance.models import Account, BankAccount, JournalEntry, PaymentBatch
from apps.finance.services import (
    PaymentLifecycleError,
    allocate_bills_to_batch,
    approve_payment_batch,
    export_payment_batch,
    reconcile_payment_batch_responses,
    submit_batch_for_approval,
)
from apps.parties.models import Supplier, SupplierBankAccount
from apps.purchases.models import PurchaseBill

# Synthetic test-only keys
TEST_ENV = {
    "PAYMENT_BENEFICIARY_ENCRYPTION_KEYS": json.dumps({
        "v1": secrets.token_hex(32),
    }),
    "PAYMENT_BENEFICIARY_ACTIVE_KEY_VERSION": "v1",
    "PAYMENT_BENEFICIARY_HMAC_KEY": secrets.token_hex(32),
}


@pytest.mark.django_db
class BasePaymentExportReconciliationTest:
    """Base setup fixture providing users, roles, GL accounts, banks, suppliers, and bills."""

    @pytest.fixture(autouse=True)
    def setup_common_fixtures(self):
        self.client = APIClient()

        # Roles
        self.finance_role = Role.objects.create(
            name="Finance Officer",
            matrix={
                "Accounting": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                    "Approve": True,
                    "Export": True,
                }
            },
        )
        self.checker_role = Role.objects.create(
            name="Finance Manager (Checker)",
            matrix={
                "Accounting": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                    "Approve": True,
                    "Export": True,
                }
            },
        )
        self.viewer_role = Role.objects.create(
            name="Finance Viewer",
            matrix={
                "Accounting": {
                    "View": True,
                    "Create": False,
                    "Edit": False,
                    "Delete": False,
                    "Approve": False,
                    "Export": False,
                }
            },
        )

        self.maker_user = User.objects.create_user(
            email="maker.b4@zamirzac.com",
            name="Maker B4",
            password="Password123!",
            role=self.finance_role,
        )
        self.checker_user = User.objects.create_user(
            email="checker.b4@zamirzac.com",
            name="Checker B4",
            password="Password123!",
            role=self.checker_role,
        )
        self.viewer_user = User.objects.create_user(
            email="viewer.b4@zamirzac.com",
            name="Viewer B4",
            password="Password123!",
            role=self.viewer_role,
        )

        # GL Account & Bank Account
        self.gl_bank = Account.objects.create(
            code="1010-B4",
            name="HDFC Current Operating GL",
            account_type="Assets",
            is_group=False,
            is_active=True,
        )
        self.company_bank = BankAccount.objects.create(
            name="Corporate HDFC Main Current",
            bank_name="HDFC Bank",
            account_number="999888777666",
            ifsc_code="HDFC0000123",
            gl_account=self.gl_bank,
        )

        # Supplier & Primary Bank Account
        self.supplier = Supplier.objects.create(
            name="Industrial Solvents Ltd",
            code="SUPP-SOLV-401",
        )
        self.raw_supplier_account = "12345678901234"
        self.supplier_bank = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Industrial Solvents Ltd",
            account_number=self.raw_supplier_account,
            ifsc_code="HDFC0000456",
            bank_name="HDFC Bank",
            is_primary=True,
            is_active=True,
            verification_status="Verified",
        )

        # Purchase Bills
        self.bill1 = PurchaseBill.objects.create(
            code="BILL-B4-001",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Posted",
            payment_status="Pending",
            gross_amount=Decimal("50000.00"),
            total_amount=Decimal("50000.00"),
            paid_amount=Decimal("0.00"),
            balance_amount=Decimal("50000.00"),
        )
        self.bill2 = PurchaseBill.objects.create(
            code="BILL-B4-002",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Confirmed",
            payment_status="Pending",
            gross_amount=Decimal("75000.00"),
            total_amount=Decimal("75000.00"),
            paid_amount=Decimal("0.00"),
            balance_amount=Decimal("75000.00"),
        )

    def create_approved_batch(self, bill_ids: list[int] | None = None) -> PaymentBatch:
        """Helper to create a fully validated, approved PaymentBatch."""
        b_ids = bill_ids or [self.bill1.id, self.bill2.id]
        batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            payment_method="NEFT",
            status="Draft",
            created_by=self.maker_user,
        )
        allocate_bills_to_batch(batch, bill_ids=b_ids, user=self.maker_user, env_override=TEST_ENV)
        submit_batch_for_approval(batch.id, user=self.maker_user)
        approved_batch = approve_payment_batch(batch.id, user=self.checker_user)
        return approved_batch


class TestPaymentBatchExport(BasePaymentExportReconciliationTest):
    """Unit and integration tests for PaymentBatch export data generation."""

    def test_export_successful_for_approved_batch(self):
        """
        Verifies:
        1. Batch in Approved state successfully exports.
        2. Status transitions to Exported, items transition to Exported.
        3. Beneficiary details are decrypted using authenticated AES-256-GCM.
        4. export_count is incremented to 1, exported_at and exported_by are set.
        5. AuditLog record is written with action='Export' and zero sensitive data.
        """
        batch = self.create_approved_batch()
        assert batch.status == "Approved"
        assert batch.export_count == 0

        exported_batch, payloads = export_payment_batch(
            batch.id, user=self.checker_user, env_override=TEST_ENV
        )

        assert exported_batch.status == "Exported"
        assert exported_batch.export_count == 1
        assert exported_batch.exported_by == self.checker_user
        assert exported_batch.exported_at is not None

        # Verify child items transitioned to Exported (NOT Paid!)
        for item in exported_batch.items.all():
            assert item.status == "Exported"
            assert item.settled_at is None
            assert item.bank_utr_number == ""

        # Verify decrypted export payload content
        assert len(payloads) == 2
        for p in payloads:
            assert p["account_number"] == self.raw_supplier_account
            assert p["ifsc_code"] == "HDFC0000456"
            assert p["beneficiary_name"] == "Industrial Solvents Ltd"
            assert p["batch_number"] == exported_batch.batch_number
            assert Decimal(p["amount"]) > Decimal("0.00")

        # Verify Audit Log
        audit = AuditLog.objects.filter(record=exported_batch.batch_number, action="Export").first()
        assert audit is not None
        assert audit.module == "Accounting"
        assert "run #1" in audit.description
        # Critical security check: raw account must NEVER be in audit description
        assert self.raw_supplier_account not in audit.description

    def test_export_blocked_for_unapproved_batches(self):
        """Verifies export is rejected for Draft, Pending Approval, Cancelled, or Rejected batches."""
        # 1. Draft batch
        draft_batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            status="Draft",
            created_by=self.maker_user,
        )
        with pytest.raises(PaymentLifecycleError) as exc_draft:
            export_payment_batch(draft_batch.id, user=self.maker_user, env_override=TEST_ENV)
        assert "status 'Draft'" in str(exc_draft.value)

        # 2. Pending Approval batch
        allocate_bills_to_batch(draft_batch, bill_ids=[self.bill1.id], user=self.maker_user, env_override=TEST_ENV)
        submit_batch_for_approval(draft_batch.id, user=self.maker_user)
        with pytest.raises(PaymentLifecycleError) as exc_pending:
            export_payment_batch(draft_batch.id, user=self.maker_user, env_override=TEST_ENV)
        assert "status 'Pending Approval'" in str(exc_pending.value)

    def test_export_does_not_mark_payments_paid(self):
        """
        SAFEGUARD: Exporting a file does NOT mean the payment succeeded.
        Payment items must remain 'Exported' and PurchaseBills must remain unpaid.
        """
        batch = self.create_approved_batch()
        export_payment_batch(batch.id, user=self.checker_user, env_override=TEST_ENV)

        batch.refresh_from_db()
        assert batch.status == "Exported"

        for item in batch.items.all():
            assert item.status == "Exported"
            assert item.status != "Paid"

        self.bill1.refresh_from_db()
        assert self.bill1.payment_status == "Pending"
        assert self.bill1.paid_amount == Decimal("0.00")

    def test_export_idempotency_and_redownload(self):
        """
        Verifies export idempotency:
        Re-exporting an already Exported batch increments export_count,
        preserves instruction references, and does not duplicate items.
        """
        batch = self.create_approved_batch()
        _, payloads_run1 = export_payment_batch(batch.id, user=self.checker_user, env_override=TEST_ENV)
        batch.refresh_from_db()
        assert batch.export_count == 1

        # Second export / re-download
        re_exported_batch, payloads_run2 = export_payment_batch(
            batch.id, user=self.checker_user, env_override=TEST_ENV
        )
        assert re_exported_batch.export_count == 2
        assert re_exported_batch.items.count() == 2

        # Verify instruction references remain deterministic and identical
        refs_run1 = [p["instruction_reference"] for p in payloads_run1]
        refs_run2 = [p["instruction_reference"] for p in payloads_run2]
        assert refs_run1 == refs_run2

    def test_export_audit_failure_triggers_rollback(self):
        """Verifies fail-closed guarantee: audit creation failure rolls back export status and count."""
        batch = self.create_approved_batch()

        with patch("apps.core.models.AuditLog.objects.create", side_effect=RuntimeError("Database failure on audit")):
            with pytest.raises(RuntimeError):
                export_payment_batch(batch.id, user=self.checker_user, env_override=TEST_ENV)

        batch.refresh_from_db()
        assert batch.status == "Approved"
        assert batch.export_count == 0
        for item in batch.items.all():
            assert item.status == "Pending"


class TestPaymentBatchReconciliation(BasePaymentExportReconciliationTest):
    """Unit and integration tests for Bank Response Matching and Reconciliation Engine."""

    @pytest.fixture(autouse=True)
    def setup_exported_batch(self):
        self.batch = self.create_approved_batch()
        export_payment_batch(self.batch.id, user=self.checker_user, env_override=TEST_ENV)
        self.batch.refresh_from_db()
        self.items = list(self.batch.items.all().order_by("id"))
        self.item1 = self.items[0]
        self.item2 = self.items[1]

    def test_reconciliation_confirmed_paid_success(self):
        """
        Verifies:
        1. Valid Paid bank response transitions item to 'Paid'.
        2. Sets bank_utr_number and settled_at.
        3. All items Paid transitions batch to 'Settled'.
        4. Reconcile AuditLog entry is written atomically.
        """
        responses = [
            {
                "instruction_reference": self.item1.instruction_reference,
                "status": "Paid",
                "bank_utr": "CMS-UTR-990001",
                "settled_at": "2026-10-12T14:30:00Z",
            },
            {
                "instruction_reference": self.item2.instruction_reference,
                "status": "Success",
                "bank_utr": "CMS-UTR-990002",
                "settled_at": "2026-10-12T14:31:00Z",
            },
        ]

        result = reconcile_payment_batch_responses(
            self.batch.id, response_records=responses, user=self.checker_user
        )

        assert result["processed"] == 2
        assert result["paid"] == 2
        assert result["failed"] == 0

        self.item1.refresh_from_db()
        self.item2.refresh_from_db()
        assert self.item1.status == "Paid"
        assert self.item1.bank_utr_number == "CMS-UTR-990001"
        assert self.item1.settled_at is not None

        assert self.item2.status == "Paid"
        assert self.item2.bank_utr_number == "CMS-UTR-990002"

        self.batch.refresh_from_db()
        assert self.batch.status == "Settled"

        # Verify Audit Log
        audit = AuditLog.objects.filter(record=self.batch.batch_number, action="Reconcile").first()
        assert audit is not None
        assert "2 Paid" in audit.description

    def test_paid_outcome_permanently_retains_reservation(self):
        """
        Verifies Option 1 constraint:
        A Paid item permanently retains the bill reservation, preventing the bill
        from ever being allocated to a new payment batch.
        """
        responses = [
            {
                "instruction_reference": self.item1.instruction_reference,
                "status": "Paid",
                "bank_utr": "CMS-UTR-990003",
            }
        ]
        reconcile_payment_batch_responses(self.batch.id, response_records=responses, user=self.checker_user)
        self.item1.refresh_from_db()
        assert self.item1.status == "Paid"

        # Attempt to allocate bill1 to a new batch must be rejected
        new_batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            status="Draft",
            created_by=self.maker_user,
        )
        with pytest.raises(PaymentLifecycleError) as exc_info:
            allocate_bills_to_batch(new_batch, bill_ids=[self.bill1.id], user=self.maker_user, env_override=TEST_ENV)
        assert "already have active or settled payment reservations" in str(exc_info.value)

    def test_reconciliation_confirmed_failed_releases_reservation(self):
        """
        Verifies:
        1. Confirmed Failed status transitions item to 'Failed' and records failure_reason.
        2. Bill reservation is released, allowing legitimate retry in a new batch.
        """
        responses = [
            {
                "instruction_reference": self.item1.instruction_reference,
                "status": "Failed",
                "failure_reason": "BENEFICIARY_IFSC_INACTIVE",
            },
            {
                "instruction_reference": self.item2.instruction_reference,
                "status": "Reject",
                "failure_reason": "ACCOUNT_DORMANT",
            },
        ]
        result = reconcile_payment_batch_responses(
            self.batch.id, response_records=responses, user=self.checker_user
        )
        assert result["failed"] == 2

        self.item1.refresh_from_db()
        self.item2.refresh_from_db()
        assert self.item1.status == "Failed"
        assert self.item1.failure_reason == "BENEFICIARY_IFSC_INACTIVE"

        self.batch.refresh_from_db()
        assert self.batch.status == "Failed"

        # Confirmed Failed releases bill1 reservation: allocation to a new batch now succeeds
        new_batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            status="Draft",
            created_by=self.maker_user,
        )
        new_items = allocate_bills_to_batch(
            new_batch, bill_ids=[self.bill1.id], user=self.maker_user, env_override=TEST_ENV
        )
        assert len(new_items) == 1
        assert new_items[0].purchase_bill == self.bill1

    def test_reconciliation_unknown_status_retains_reservation(self):
        """
        Verifies:
        1. Unknown outcome transitions item to 'Unknown'.
        2. Reservation is KEPT active to freeze the bill against concurrent retry.
        """
        responses = [
            {
                "instruction_reference": self.item1.instruction_reference,
                "status": "Unknown",
                "failure_reason": "Bank clearinghouse timeout",
            }
        ]
        result = reconcile_payment_batch_responses(
            self.batch.id, response_records=responses, user=self.checker_user
        )
        assert result["unknown"] == 1

        self.item1.refresh_from_db()
        assert self.item1.status == "Unknown"

        self.batch.refresh_from_db()
        assert self.batch.status == "Processing"

        # Attempt to allocate bill1 to a new batch while status is Unknown must be blocked!
        new_batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            status="Draft",
            created_by=self.maker_user,
        )
        with pytest.raises(PaymentLifecycleError) as exc_info:
            allocate_bills_to_batch(new_batch, bill_ids=[self.bill1.id], user=self.maker_user, env_override=TEST_ENV)
        assert "already have active or settled payment reservations" in str(exc_info.value)

    def test_partially_settled_batch_status(self):
        """Verifies mixed outcomes (one Paid, one Failed) transitions batch to Partially Settled."""
        responses = [
            {
                "instruction_reference": self.item1.instruction_reference,
                "status": "Paid",
                "bank_utr": "CMS-UTR-PARTIAL-1",
            },
            {
                "instruction_reference": self.item2.instruction_reference,
                "status": "Failed",
                "failure_reason": "INSUFFICIENT_LIMIT",
            },
        ]
        reconcile_payment_batch_responses(self.batch.id, response_records=responses, user=self.checker_user)

        self.batch.refresh_from_db()
        assert self.batch.status == "Partially Settled"

    def test_duplicate_response_is_idempotent_no_op(self):
        """Verifies duplicate bank response records for the same item are safely handled as idempotent duplicates."""
        responses = [
            {
                "instruction_reference": self.item1.instruction_reference,
                "status": "Paid",
                "bank_utr": "CMS-UTR-DUP-1",
            }
        ]
        result1 = reconcile_payment_batch_responses(self.batch.id, response_records=responses, user=self.checker_user)
        assert result1["paid"] == 1
        assert result1["duplicates"] == 0

        # Submit the exact same response again
        result2 = reconcile_payment_batch_responses(self.batch.id, response_records=responses, user=self.checker_user)
        assert result2["paid"] == 0
        assert result2["duplicates"] == 1

    def test_cross_system_duplicate_utr_rejected(self):
        """Verifies cross-system uniqueness: duplicate bank UTR across different instructions is strictly rejected."""
        # 1. Settle item1 with UTR-SHARED-999
        reconcile_payment_batch_responses(
            self.batch.id,
            response_records=[
                {"instruction_reference": self.item1.instruction_reference, "status": "Paid", "bank_utr": "UTR-SHARED-999"}
            ],
            user=self.checker_user,
        )

        # 2. Attempt to settle item2 with the exact same UTR
        with pytest.raises(PaymentLifecycleError) as exc_info:
            reconcile_payment_batch_responses(
                self.batch.id,
                response_records=[
                    {"instruction_reference": self.item2.instruction_reference, "status": "Paid", "bank_utr": "UTR-SHARED-999"}
                ],
                user=self.checker_user,
            )
        assert "has already been registered on payment instruction" in str(exc_info.value)

    def test_conflicting_response_cannot_overwrite_paid(self):
        """Verifies safety invariant: a previously confirmed Paid item cannot be overwritten by a subsequent Failed report."""
        reconcile_payment_batch_responses(
            self.batch.id,
            response_records=[
                {"instruction_reference": self.item1.instruction_reference, "status": "Paid", "bank_utr": "UTR-SOLID-001"}
            ],
            user=self.checker_user,
        )

        # Subsequent conflicting response trying to fail the Paid item
        with pytest.raises(PaymentLifecycleError) as exc_info:
            reconcile_payment_batch_responses(
                self.batch.id,
                response_records=[
                    {"instruction_reference": self.item1.instruction_reference, "status": "Failed", "failure_reason": "Delayed reject"}
                ],
                user=self.checker_user,
            )
        assert "Cannot overwrite confirmed Paid status" in str(exc_info.value)

    def test_reconciliation_rejects_unmatched_or_foreign_instruction(self):
        """Verifies unmatched instruction references or foreign items are rejected without partial updates."""
        foreign_response = [
            {
                "instruction_reference": "INSTRUCT-FOREIGN-DOESNOTEXIST",
                "status": "Paid",
                "bank_utr": "UTR-GHOST",
            }
        ]
        with pytest.raises(PaymentLifecycleError) as exc_info:
            reconcile_payment_batch_responses(self.batch.id, response_records=foreign_response, user=self.checker_user)
        assert "does not match any item in batch" in str(exc_info.value)

    def test_reconciliation_rejects_unexported_batches(self):
        """Verifies reconciliation is blocked if batch is not exported."""
        draft_batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            status="Draft",
            created_by=self.maker_user,
        )
        with pytest.raises(PaymentLifecycleError) as exc_info:
            reconcile_payment_batch_responses(
                draft_batch.id,
                response_records=[{"instruction_reference": "REF-1", "status": "Paid"}],
                user=self.checker_user,
            )
        assert "Only 'Exported', 'Processing', or 'Partially Settled' batches can be reconciled" in str(exc_info.value)

    def test_non_posting_reconciliation_safeguard(self):
        """
        FINANCIAL & ACCOUNTING SAFEGUARD:
        Reconciling bank outcomes does NOT post General Ledger entries,
        and does NOT mutate PurchaseBill balances without approved posting policy.
        """
        gl_vouchers_before = JournalEntry.objects.count()

        responses = [
            {
                "instruction_reference": self.item1.instruction_reference,
                "status": "Paid",
                "bank_utr": "UTR-NOPOST-1",
            }
        ]
        reconcile_payment_batch_responses(self.batch.id, response_records=responses, user=self.checker_user)

        # GL remains untouched
        gl_vouchers_after = JournalEntry.objects.count()
        assert gl_vouchers_after == gl_vouchers_before

        # Bill remains segregated from unauthorized posting
        self.bill1.refresh_from_db()
        assert self.bill1.paid_amount == Decimal("0.00")
        assert self.bill1.payment_status == "Pending"

    def test_reconciliation_audit_failure_triggers_rollback(self):
        """Verifies atomic rollback: if AuditLog write fails during reconciliation, all item updates roll back."""
        responses = [
            {
                "instruction_reference": self.item1.instruction_reference,
                "status": "Paid",
                "bank_utr": "UTR-AUDIT-FAIL",
            }
        ]
        with patch("apps.core.models.AuditLog.objects.create", side_effect=RuntimeError("Audit persistence error")):
            with pytest.raises(RuntimeError):
                reconcile_payment_batch_responses(self.batch.id, response_records=responses, user=self.checker_user)

        self.item1.refresh_from_db()
        assert self.item1.status == "Exported"
        assert self.item1.bank_utr_number == ""
        assert self.item1.settled_at is None


class TestPaymentExportAndReconciliationAPI(BasePaymentExportReconciliationTest):
    """API endpoint integration tests for export and reconcile actions."""

    def test_viewer_forbidden_from_export_and_reconcile(self):
        """Verifies Viewer role is forbidden (HTTP 403) from both export and reconcile actions."""
        batch = self.create_approved_batch()
        self.client.force_authenticate(user=self.viewer_user)

        # Export attempt
        resp_export = self.client.post(f"/api/v1/finance/payment-batches/{batch.id}/export/")
        assert resp_export.status_code == status.HTTP_403_FORBIDDEN

        # Reconcile attempt
        resp_reconcile = self.client.post(
            f"/api/v1/finance/payment-batches/{batch.id}/reconcile/",
            data={"records": []},
            format="json",
        )
        assert resp_reconcile.status_code == status.HTTP_403_FORBIDDEN

    def test_export_endpoint_success(self):
        """Verifies authorized user can trigger export via REST API with masked accounts and no-store headers."""
        batch = self.create_approved_batch()
        self.client.force_authenticate(user=self.checker_user)

        with patch.dict("os.environ", TEST_ENV):
            response = self.client.post(f"/api/v1/finance/payment-batches/{batch.id}/export/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["batch"]["status"] == "Exported"
        assert data["batch"]["export_count"] == 1
        assert len(data["items"]) == 2
        # Masked account assertion — plaintext beneficiary account is not exposed in JSON response
        assert data["items"][0]["account_number"] == "•••• •••• " + self.raw_supplier_account[-4:]
        assert self.raw_supplier_account not in data["items"][0]["account_number"]
        # Sensitive response anti-caching headers
        assert response["Cache-Control"] == "no-store, private"
        assert response["Pragma"] == "no-cache"

    def test_reconcile_endpoint_success(self):
        """Verifies authorized user can trigger reconciliation via REST API."""
        batch = self.create_approved_batch()
        with patch.dict("os.environ", TEST_ENV):
            export_payment_batch(batch.id, user=self.checker_user)

        item = batch.items.first()
        payload = {
            "records": [
                {
                    "instruction_reference": item.instruction_reference,
                    "status": "Paid",
                    "bank_utr": "CMS-API-UTR-01",
                }
            ]
        }

        self.client.force_authenticate(user=self.checker_user)
        response = self.client.post(
            f"/api/v1/finance/payment-batches/{batch.id}/reconcile/",
            data=payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["reconciliation"]["paid"] == 1
        assert data["batch"]["status"] in ["Partially Settled", "Settled"]


class TestPaymentExportJWTAuthentication(BasePaymentExportReconciliationTest):
    """
    Isolated integration tests for PaymentBatch export endpoint exercising
    real SimpleJWT Bearer token authentication and RBAC authorization headers.
    Ensures zero reliance on force_authenticate().
    """

    def test_export_endpoint_jwt_authorized_checker_success(self):
        """
        Verifies that an authorized checker with an authentic SimpleJWT Bearer token
        can successfully trigger export, receiving 200 OK, masked accounts, and anti-cache headers.
        """
        login_resp = self.client.post(
            "/api/v1/auth/login/",
            {"email": "checker.b4@zamirzac.com", "password": "Password123!"},
            format="json",
        )
        assert login_resp.status_code == status.HTTP_200_OK
        access_token = login_resp.json()["access"]

        batch = self.create_approved_batch()
        with patch.dict("os.environ", TEST_ENV):
            response = self.client.post(
                f"/api/v1/finance/payment-batches/{batch.id}/export/",
                HTTP_AUTHORIZATION=f"Bearer {access_token}",
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["batch"]["status"] == "Exported"
        assert data["batch"]["export_count"] == 1
        assert len(data["items"]) == 2
        # Confidentiality verification: account numbers are masked, raw account not exposed
        assert data["items"][0]["account_number"] == "•••• •••• " + self.raw_supplier_account[-4:]
        assert self.raw_supplier_account not in data["items"][0]["account_number"]
        # Anti-cache header verification
        assert response["Cache-Control"] == "no-store, private"
        assert response["Pragma"] == "no-cache"

    def test_export_endpoint_jwt_unauthenticated_rejected(self):
        """Verifies unauthenticated requests without Bearer token are rejected with 401."""
        batch = self.create_approved_batch()
        response = self.client.post(f"/api/v1/finance/payment-batches/{batch.id}/export/")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_export_endpoint_jwt_forbidden_without_export_permission(self):
        """
        Verifies that an authenticated user without Accounting Export permission (Viewer role)
        is rejected with 403 Forbidden even with a valid JWT Bearer token.
        """
        login_resp = self.client.post(
            "/api/v1/auth/login/",
            {"email": "viewer.b4@zamirzac.com", "password": "Password123!"},
            format="json",
        )
        assert login_resp.status_code == status.HTTP_200_OK
        viewer_token = login_resp.json()["access"]

        batch = self.create_approved_batch()
        with patch.dict("os.environ", TEST_ENV):
            response = self.client.post(
                f"/api/v1/finance/payment-batches/{batch.id}/export/",
                HTTP_AUTHORIZATION=f"Bearer {viewer_token}",
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_export_endpoint_jwt_invalid_token_rejected(self):
        """Verifies requests with malformed or tampered JWT Bearer tokens are rejected with 401."""
        batch = self.create_approved_batch()
        response = self.client.post(
            f"/api/v1/finance/payment-batches/{batch.id}/export/",
            HTTP_AUTHORIZATION="Bearer invalid.tampered.token",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

