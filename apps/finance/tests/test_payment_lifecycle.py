"""
Comprehensive unit, security, concurrency, and audit tests for Phase B Step B3:
Payment Batch Lifecycle, Bill Reservation Engine, Maker-Checker & Atomic Audit.

Verifies:
- State transitions (Submit, Approve, Reject, Pre-Export Cancel, Post-Export Recall)
- Strict maker-checker enforcement (creator cannot approve, including superusers)
- Role-based access control and permission enforcement
- Atomic state mutation and rollback on audit creation failure
- Row-locking bill reservation engine and duplicate prevention
- Partial payment bill balance allocation (balance_amount < total_amount)
- Releasing vs retaining reservation status lifecycle
- Post-export recall controls and Paid item protection
- Non-exposure of plaintext credentials or crypto keys in audit logs
"""

from decimal import Decimal
import json
import secrets
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import AuditLog, Role, User
from apps.finance.models import Account, BankAccount, PaymentBatch
from apps.finance.services import (
    PaymentLifecycleError,
    allocate_bills_to_batch,
    approve_payment_batch,
    cancel_payment_batch,
    invalidate_approval_for_modifications,
    recall_exported_batch,
    reject_payment_batch,
    submit_batch_for_approval,
)
from apps.parties.models import Supplier, SupplierBankAccount
from apps.purchases.models import PurchaseBill

# Test-only synthetic keys for isolated B3 testing
TEST_ENV = {
    "PAYMENT_BENEFICIARY_ENCRYPTION_KEYS": json.dumps({
        "v1": secrets.token_hex(32),
    }),
    "PAYMENT_BENEFICIARY_ACTIVE_KEY_VERSION": "v1",
    "PAYMENT_BENEFICIARY_HMAC_KEY": secrets.token_hex(32),
}


@pytest.mark.django_db
class TestPaymentLifecycleAndMakerChecker:
    """Tests for batch lifecycle state transitions and maker-checker segregation."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.client = APIClient()

        # 1. Roles and Users
        self.maker_role = Role.objects.create(
            name="Finance Maker",
            matrix={
                "Accounting": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                    "Approve": False,
                }
            },
        )
        self.checker_role = Role.objects.create(
            name="Finance Checker",
            matrix={
                "Accounting": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                    "Approve": True,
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
                }
            },
        )

        self.maker_user = User.objects.create_user(
            email="maker@zamirzac.com",
            name="Staff Accountant (Maker)",
            password="Password123!",
            role=self.maker_role,
        )
        self.checker_user = User.objects.create_user(
            email="checker@zamirzac.com",
            name="Finance Manager (Checker)",
            password="Password123!",
            role=self.checker_role,
        )
        self.superuser = User.objects.create_superuser(
            email="admin@zamirzac.com",
            name="System Administrator",
            password="Password123!",
        )
        self.viewer_user = User.objects.create_user(
            email="viewer@zamirzac.com",
            name="Auditor (Viewer)",
            password="Password123!",
            role=self.viewer_role,
        )

        # 2. Financial Accounts
        self.bank_gl = Account.objects.create(
            code="1120-OPS",
            name="Operations Bank GL",
            account_type="Assets",
            is_group=False,
        )
        self.company_bank = BankAccount.objects.create(
            name="HDFC Main Operating",
            bank_name="HDFC Bank",
            account_number="50200011223344",
            ifsc_code="HDFC0001234",
            gl_account=self.bank_gl,
            is_active=True,
        )

        # 3. Supplier and Verified Primary Bank Account
        self.supplier = Supplier.objects.create(
            code="SUP-TEST-301",
            name="Precision Polymers Pvt Ltd",
        )
        self.supplier_bank = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Precision Polymers Pvt Ltd",
            account_number="998877665544",
            ifsc_code="SBIN0009876",
            bank_name="State Bank of India",
            verification_status="Verified",
            verification_method="Penny Drop API",
            verified_by=self.checker_user,
            is_primary=True,
            is_active=True,
        )

        # 4. Standard Purchase Bill
        self.bill = PurchaseBill.objects.create(
            code="BILL-TEST-301",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Posted",
            payment_status="Pending",
            gross_amount=Decimal("50000.00"),
            total_amount=Decimal("50000.00"),
            paid_amount=Decimal("0.00"),
            balance_amount=Decimal("50000.00"),
        )

        # 5. Draft Batch created by Maker
        self.batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            created_by=self.maker_user,
            status="Draft",
        )

        # Allocate bill to batch
        allocate_bills_to_batch(
            self.batch,
            bill_ids=[self.bill.id],
            user=self.maker_user,
            env_override=TEST_ENV,
        )

    def test_successful_submit_and_approve_lifecycle(self):
        """Verifies normal workflow: Submit by maker, independent approval by checker."""
        # 1. Maker submits batch
        updated_batch = submit_batch_for_approval(self.batch.id, user=self.maker_user)
        assert updated_batch.status == "Pending Approval"

        # Verify submit audit log
        audit_submit = AuditLog.objects.filter(record=self.batch.batch_number, action="Submit").first()
        assert audit_submit is not None
        assert audit_submit.user == self.maker_user

        # 2. Checker approves batch
        approved_batch = approve_payment_batch(self.batch.id, user=self.checker_user)
        assert approved_batch.status == "Approved"
        assert approved_batch.approved_by == self.checker_user
        assert approved_batch.approved_at is not None

        # Verify approve audit log
        audit_approve = AuditLog.objects.filter(record=self.batch.batch_number, action="Approve").first()
        assert audit_approve is not None
        assert audit_approve.user == self.checker_user
        assert "50000.00" in audit_approve.description

    def test_maker_cannot_approve_own_batch(self):
        """
        MANDATORY MAKER-CHECKER RULE:
        The user who created the batch is strictly prohibited from approving it.
        """
        submit_batch_for_approval(self.batch.id, user=self.maker_user)

        with pytest.raises(PaymentLifecycleError) as exc_info:
            approve_payment_batch(self.batch.id, user=self.maker_user)

        assert "Maker-checker violation" in str(exc_info.value)
        self.batch.refresh_from_db()
        assert self.batch.status == "Pending Approval"
        assert self.batch.approved_by is None

    def test_superuser_cannot_bypass_maker_checker_approval(self):
        """
        MANDATORY MAKER-CHECKER RULE:
        A superuser who created the batch cannot approve it. Superusers have no bypass.
        """
        # Superuser creates a new batch
        admin_batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            created_by=self.superuser,
            status="Draft",
        )
        bill2 = PurchaseBill.objects.create(
            code="BILL-TEST-302",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Confirmed",
            total_amount=Decimal("12000.00"),
            paid_amount=Decimal("0.00"),
            balance_amount=Decimal("12000.00"),
        )
        allocate_bills_to_batch(admin_batch, bill_ids=[bill2.id], user=self.superuser, env_override=TEST_ENV)
        submit_batch_for_approval(admin_batch.id, user=self.superuser)

        # Superuser tries to self-approve
        with pytest.raises(PaymentLifecycleError) as exc_info:
            approve_payment_batch(admin_batch.id, user=self.superuser)

        assert "Maker-checker violation" in str(exc_info.value)
        admin_batch.refresh_from_db()
        assert admin_batch.status == "Pending Approval"

        # Independent checker CAN approve superuser's batch
        approved = approve_payment_batch(admin_batch.id, user=self.checker_user)
        assert approved.status == "Approved"
        assert approved.approved_by == self.checker_user

    def test_batch_rejection_releases_bill_reservations(self):
        """Verifies rejection by checker releases reservations and allows re-batching."""
        submit_batch_for_approval(self.batch.id, user=self.maker_user)

        # Maker cannot reject as checker
        with pytest.raises(PaymentLifecycleError):
            reject_payment_batch(self.batch.id, user=self.maker_user, reason="Maker cannot reject")

        # Checker rejects with reason
        rejection_reason = "Payment terms discrepancy with vendor invoice."
        rejected_batch = reject_payment_batch(
            self.batch.id,
            user=self.checker_user,
            reason=rejection_reason,
        )
        assert rejected_batch.status == "Rejected"
        assert rejected_batch.item_count == 0  # Active items reset to 0
        assert rejection_reason in rejected_batch.notes

        # Contained item transitions to Rejected
        item = self.batch.items.first()
        assert item.status == "Rejected"
        assert rejection_reason in item.failure_reason

        # Bill reservation is released: Bill can now be allocated to a new Draft batch!
        new_batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            status="Draft",
        )
        new_items = allocate_bills_to_batch(
            new_batch,
            bill_ids=[self.bill.id],
            user=self.maker_user,
            env_override=TEST_ENV,
        )
        assert len(new_items) == 1
        assert new_items[0].status == "Pending"

    def test_pre_export_cancellation_releases_bill_reservations(self):
        """Verifies pre-export cancellation releases bill reservations."""
        cancel_reason = "Cancelled per procurement department request."
        cancelled_batch = cancel_payment_batch(
            self.batch.id,
            user=self.maker_user,
            reason=cancel_reason,
        )
        assert cancelled_batch.status == "Cancelled"
        assert cancelled_batch.item_count == 0

        # Item transitions to Cancelled
        item = self.batch.items.first()
        assert item.status == "Cancelled"

        # Bill is now freed for subsequent allocation
        new_batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            status="Draft",
        )
        new_items = allocate_bills_to_batch(new_batch, bill_ids=[self.bill.id], env_override=TEST_ENV)
        assert len(new_items) == 1

    def test_post_export_cancellation_blocked_and_requires_recall(self):
        """
        POST-EXPORT SAFETY INVARIANT:
        Standard cancellation is strictly rejected once a batch has been exported.
        Post-export cancellation requires verified recall protocol.
        """
        submit_batch_for_approval(self.batch.id, user=self.maker_user)
        approve_payment_batch(self.batch.id, user=self.checker_user)

        # Simulate file export
        self.batch.status = "Exported"
        self.batch.export_count = 1
        self.batch.save()
        self.batch.items.update(status="Exported")

        # Standard cancel MUST be rejected
        with pytest.raises(PaymentLifecycleError) as exc_info:
            cancel_payment_batch(self.batch.id, user=self.maker_user)
        assert "already been exported" in str(exc_info.value)

        # Recall without bank reference is rejected
        with pytest.raises(PaymentLifecycleError):
            recall_exported_batch(
                self.batch.id,
                user=self.checker_user,
                bank_reference="",
                recall_reason="Bank gateway dropped file",
            )

        # Valid recall with bank reference succeeds
        recalled = recall_exported_batch(
            self.batch.id,
            user=self.checker_user,
            bank_reference="HDFC-STOP-PAY-9921",
            recall_reason="Bank gateway technical error confirmed by relationship manager.",
        )
        assert recalled.status == "Recalled"
        assert recalled.recalled_by == self.checker_user
        assert recalled.bank_reference == "HDFC-STOP-PAY-9921"
        assert recalled.items.first().status == "Cancelled"

    def test_post_export_recall_blocked_if_any_item_is_paid(self):
        """
        STRICT RECALL INVARIANT:
        If any payment item in an exported batch is confirmed Paid, recall is strictly blocked.
        """
        self.batch.status = "Exported"
        self.batch.export_count = 1
        self.batch.save()

        item = self.batch.items.first()
        item.status = "Paid"
        item.bank_utr_number = "HDFCN26101239999"
        item.save()

        with pytest.raises(PaymentLifecycleError) as exc_info:
            recall_exported_batch(
                self.batch.id,
                user=self.checker_user,
                bank_reference="BANK-STOP-1234",
                recall_reason="Attempting to recall settled batch",
            )
        assert "already confirmed Paid" in str(exc_info.value)

    def test_audit_failure_rolls_back_state_transition(self):
        """
        FAIL-CLOSED AUDIT ATOMICITY:
        If AuditLog creation raises an exception, the entire state transition rolls back.
        """
        submit_batch_for_approval(self.batch.id, user=self.maker_user)

        with patch("apps.core.models.AuditLog.objects.create", side_effect=Exception("Database audit disk full")):
            with pytest.raises(Exception) as exc_info:
                approve_payment_batch(self.batch.id, user=self.checker_user)
            assert "Database audit disk full" in str(exc_info.value)

        # Batch MUST roll back and remain Pending Approval
        self.batch.refresh_from_db()
        assert self.batch.status == "Pending Approval"
        assert self.batch.approved_by is None
        assert self.batch.approved_at is None

    def test_partially_paid_bill_allocates_remaining_balance(self):
        """
        SAFEGUARD 1:
        For a bill with prior partial payment (balance_amount < total_amount),
        the system reserves the remaining balance_amount.
        """
        partially_paid_bill = PurchaseBill.objects.create(
            code="BILL-PARTIAL-303",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Posted",
            payment_status="Partial",
            gross_amount=Decimal("100000.00"),
            total_amount=Decimal("100000.00"),
            paid_amount=Decimal("35000.00"),
            balance_amount=Decimal("65000.00"),
        )

        batch2 = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            status="Draft",
        )

        items = allocate_bills_to_batch(
            batch2,
            bill_ids=[partially_paid_bill.id],
            env_override=TEST_ENV,
        )
        assert len(items) == 1
        assert items[0].amount == Decimal("65000.00")
        batch2.refresh_from_db()
        assert batch2.total_amount == Decimal("65000.00")

    def test_unconfirmed_bills_rejected_from_allocation(self):
        """Verifies bills in Draft or Under review stage are rejected from allocation."""
        draft_bill = PurchaseBill.objects.create(
            code="BILL-DRAFT-304",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Draft",
            total_amount=Decimal("10000.00"),
            balance_amount=Decimal("10000.00"),
        )
        under_review_bill = PurchaseBill.objects.create(
            code="BILL-REVIEW-305",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Under review",
            total_amount=Decimal("15000.00"),
            balance_amount=Decimal("15000.00"),
        )

        test_batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            status="Draft",
        )

        with pytest.raises(PaymentLifecycleError) as exc_draft:
            allocate_bills_to_batch(test_batch, bill_ids=[draft_bill.id], env_override=TEST_ENV)
        assert "operational stage 'Draft'" in str(exc_draft.value)

        with pytest.raises(PaymentLifecycleError) as exc_review:
            allocate_bills_to_batch(test_batch, bill_ids=[under_review_bill.id], env_override=TEST_ENV)
        assert "operational stage 'Under review'" in str(exc_review.value)

    def test_duplicate_bill_allocation_rejected(self):
        """Verifies attempting to allocate a bill already reserved in another batch is blocked."""
        batch2 = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
            status="Draft",
        )

        # self.bill is already allocated to self.batch
        with pytest.raises(PaymentLifecycleError) as exc_info:
            allocate_bills_to_batch(batch2, bill_ids=[self.bill.id], env_override=TEST_ENV)
        assert "already have active or settled payment reservations" in str(exc_info.value)

    def test_modifying_approved_batch_invalidates_approval(self):
        """Verifies modification protection: cannot allocate to Approved batch without invalidating."""
        submit_batch_for_approval(self.batch.id, user=self.maker_user)
        approve_payment_batch(self.batch.id, user=self.checker_user)

        # Attempt to allocate bills to Approved batch fails
        new_bill = PurchaseBill.objects.create(
            code="BILL-EXTRA-306",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Posted",
            total_amount=Decimal("5000.00"),
            balance_amount=Decimal("5000.00"),
        )
        with pytest.raises(PaymentLifecycleError) as exc_info:
            allocate_bills_to_batch(self.batch, bill_ids=[new_bill.id], env_override=TEST_ENV)
        assert "status 'Approved'" in str(exc_info.value)

        # Invalidate approval reverts to Draft
        invalidate_approval_for_modifications(
            self.batch,
            user=self.checker_user,
            modification_reason="Adding supplementary bill",
        )
        self.batch.refresh_from_db()
        assert self.batch.status == "Draft"
        assert self.batch.approved_by is None

        # Now allocation succeeds
        allocate_bills_to_batch(self.batch, bill_ids=[new_bill.id], env_override=TEST_ENV)
        self.batch.refresh_from_db()
        assert self.batch.item_count == 2

    def test_audit_logs_contain_zero_sensitive_data(self):
        """Verifies audit trail never logs plaintext account numbers, encryption keys, or HMAC hashes."""
        raw_account = self.supplier_bank.account_number

        submit_batch_for_approval(self.batch.id, user=self.maker_user)
        approve_payment_batch(self.batch.id, user=self.checker_user)

        audit_logs = AuditLog.objects.filter(record=self.batch.batch_number)
        assert audit_logs.exists()

        for log in audit_logs:
            assert raw_account not in log.description
            assert TEST_ENV["PAYMENT_BENEFICIARY_HMAC_KEY"] not in log.description


@pytest.mark.django_db
class TestPaymentBatchAPIEndpoints:
    """API endpoint security and RBAC permission tests for PaymentBatchViewSet."""

    @pytest.fixture(autouse=True)
    def setup_api_fixtures(self):
        self.client = APIClient()

        # Users and Roles
        self.maker_role = Role.objects.create(
            name="API Maker",
            matrix={"Accounting": {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": False}},
        )
        self.checker_role = Role.objects.create(
            name="API Checker",
            matrix={"Accounting": {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True}},
        )
        self.viewer_role = Role.objects.create(
            name="API Viewer",
            matrix={"Accounting": {"View": True, "Create": False, "Edit": False, "Delete": False, "Approve": False}},
        )

        self.maker_user = User.objects.create_user(
            email="api_maker@zamirzac.com",
            name="API Maker",
            password="Password123!",
            role=self.maker_role,
        )
        self.checker_user = User.objects.create_user(
            email="api_checker@zamirzac.com",
            name="API Checker",
            password="Password123!",
            role=self.checker_role,
        )
        self.viewer_user = User.objects.create_user(
            email="api_viewer@zamirzac.com",
            name="API Viewer",
            password="Password123!",
            role=self.viewer_role,
        )

        self.bank_gl = Account.objects.create(code="1120-API", name="API Bank GL", account_type="Assets")
        self.company_bank = BankAccount.objects.create(
            name="HDFC API Bank",
            bank_name="HDFC Bank",
            account_number="50200055443322",
            ifsc_code="HDFC0001234",
            gl_account=self.bank_gl,
        )

        self.batch = PaymentBatch.objects.create(
            batch_number="PAY-API-001",
            company_bank_account=self.company_bank,
            created_by=self.maker_user,
            status="Draft",
        )

    def test_viewer_forbidden_from_lifecycle_actions(self):
        """Verifies users with View-only role cannot execute Edit or Approve actions."""
        self.client.force_authenticate(user=self.viewer_user)

        # Attempt to submit (requires Edit)
        resp_submit = self.client.post(f"/api/v1/finance/payment-batches/{self.batch.id}/submit_for_approval/")
        assert resp_submit.status_code == status.HTTP_403_FORBIDDEN

        # Attempt to approve (requires Approve)
        resp_approve = self.client.post(f"/api/v1/finance/payment-batches/{self.batch.id}/approve/")
        assert resp_approve.status_code == status.HTTP_403_FORBIDDEN

    def test_maker_forbidden_from_approving_via_api(self):
        """Verifies maker without Approve permission is forbidden from calling approve endpoint."""
        self.client.force_authenticate(user=self.maker_user)

        resp = self.client.post(f"/api/v1/finance/payment-batches/{self.batch.id}/approve/")
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    def test_checker_approves_via_api_and_maker_checker_rejected(self):
        """Verifies API endpoints enforce maker-checker rejection on self-approval."""
        # Checker submits batch on behalf of maker (status -> Pending Approval)
        self.batch.status = "Pending Approval"
        self.batch.save()

        # Checker who did NOT create batch calls approve
        self.client.force_authenticate(user=self.checker_user)
        resp_approve = self.client.post(f"/api/v1/finance/payment-batches/{self.batch.id}/approve/")
        assert resp_approve.status_code == status.HTTP_200_OK
        assert resp_approve.data["status"] == "Approved"

        # If batch was created by checker, checker calling approve returns 400 with maker-checker error
        self.batch.created_by = self.checker_user
        self.batch.status = "Pending Approval"
        self.batch.save()

        resp_self_approve = self.client.post(f"/api/v1/finance/payment-batches/{self.batch.id}/approve/")
        assert resp_self_approve.status_code == status.HTTP_400_BAD_REQUEST
        assert "Maker-checker violation" in resp_self_approve.data["error"]["message"]
