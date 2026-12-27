"""
Payment Batch Lifecycle, Bill Reservation Engine, Maker-Checker & Atomic Audit.
Phase B Step B3: Bank Payment File Management.

Provides:
- Transaction-safe bill allocation & reservation with deterministic row locking (select_for_update).
- Full-bill exclusive reservation respecting existing partial payments (balance_amount).
- Maker-checker separation: creators strictly barred from approving their own batches (including superusers).
- State transitions: submit, approve, reject, pre-export cancel, and post-export verified recall.
- Atomic state mutation + AuditLog logging with fail-closed rollback.
- Protection against modifying approved batches without invalidating approval.
- Zero plaintext or cryptographic secret leakage in audit logs or exceptions.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.common.gst import gst_registered
from apps.core.models import AuditLog
from apps.finance.crypto import (
    build_payment_item_export_payload,
    snapshot_item_beneficiary,
)
from apps.finance.models import (
    Account,
    AccountingPeriod,
    CashAccount,
    FinanceSequence,
    FiscalYear,
    JournalEntry,
    JournalEntryLine,
    PaymentBatch,
    PaymentBatchItem,
)
from apps.parties.models import SupplierBankAccount
from apps.purchases.models import PurchaseBill

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser


class PaymentLifecycleError(ValidationError):
    """Domain error for invalid payment batch lifecycle state transitions."""


# ==============================================================================
# Bill Reservation & Allocation Engine
# ==============================================================================


def allocate_bills_to_batch(
    batch: PaymentBatch,
    bill_ids: list[int],
    user: AbstractBaseUser | None = None,
    env_override: dict[str, str] | None = None,
) -> list[PaymentBatchItem]:
    """
    Allocates and reserves purchase bills for a draft payment batch.
    Uses deterministic row locking (select_for_update ordered by primary key ascending)
    to serialize concurrent reservation attempts and prevent race conditions.

    Invariants:
    1. Batch must be in 'Draft' status. Approved batches cannot accept new bills.
    2. Bills are locked in ascending ID order to prevent database deadlocks.
    3. Bills must be confirmed/posted (stage in ['Confirmed', 'Posted']) and have balance_amount > 0.
    4. Bills with prior partial payments (balance_amount < total_amount) are reserved for balance_amount.
    5. Bills must not be referenced by an active or settled PaymentBatchItem.
    6. Supplier must have an active, verified, approved primary bank account.
    7. Atomically creates PaymentBatchItem and writes AuditLog in a single transaction.
    """
    if not bill_ids:
        raise PaymentLifecycleError("No purchase bills specified for allocation.")

    # Deduplicate IDs while preserving stable ordering
    sorted_bill_ids = sorted(list(set(bill_ids)))

    created_items: list[PaymentBatchItem] = []

    with transaction.atomic():
        # Lock batch row to prevent concurrent modification and ensure fresh status
        batch_id = batch.id if hasattr(batch, "id") else batch
        locked_batch = PaymentBatch.objects.select_for_update().get(id=batch_id)

        if locked_batch.status != "Draft":
            raise PaymentLifecycleError(
                f"Cannot allocate bills to batch {locked_batch.batch_number} in status '{locked_batch.status}'. "
                "Bills can only be allocated to 'Draft' batches."
            )

        # Deterministic row-level locking on purchase bills (ordered by ID ascending)
        locked_bills = list(
            PurchaseBill.objects.select_for_update()
            .filter(id__in=sorted_bill_ids)
            .order_by("id")
        )

        found_ids = {b.id for b in locked_bills}
        missing_ids = set(sorted_bill_ids) - found_ids
        if missing_ids:
            raise PaymentLifecycleError(f"Purchase bills not found: {sorted(list(missing_ids))}")

        # Check existing reservations across the database
        retaining_statuses = ["Pending", "Exported", "Processing", "Unknown", "Paid"]
        conflicting_items = PaymentBatchItem.objects.filter(
            purchase_bill_id__in=sorted_bill_ids,
            status__in=retaining_statuses,
        ).values_list("purchase_bill__code", flat=True)

        if conflicting_items:
            conflicts_list = ", ".join(conflicting_items)
            raise PaymentLifecycleError(
                f"The following bills already have active or settled payment reservations: {conflicts_list}"
            )

        for bill in locked_bills:
            # Stage validation: bills in Draft or Under review cannot be paid
            if bill.stage not in ["Confirmed", "Posted"]:
                raise PaymentLifecycleError(
                    f"Bill {bill.code} is in operational stage '{bill.stage}'. "
                    "Only 'Confirmed' or 'Posted' bills are eligible for payment."
                )

            # Payment status validation
            if bill.payment_status == "Paid" or bill.balance_amount <= Decimal("0.00"):
                raise PaymentLifecycleError(
                    f"Bill {bill.code} is already fully paid or has zero balance."
                )

            # Retrieve active, verified primary bank account for supplier
            primary_account = (
                SupplierBankAccount.objects.filter(
                    supplier=bill.supplier,
                    is_primary=True,
                    is_active=True,
                )
                .select_related("supplier")
                .first()
            )

            if not primary_account:
                raise PaymentLifecycleError(
                    f"Supplier '{bill.supplier.name}' has no active primary bank account."
                )

            if primary_account.verification_status != "Verified":
                raise PaymentLifecycleError(
                    f"Primary bank account for supplier '{bill.supplier.name}' is not verified "
                    f"(status: '{primary_account.verification_status}')."
                )

            if primary_account.duplicate_detected and not primary_account.compliance_notes:
                raise PaymentLifecycleError(
                    f"Primary bank account for supplier '{bill.supplier.name}' is flagged as a "
                    "shared/duplicate account and requires compliance approval notes before payment."
                )

            # Full-bill reservation for remaining payable balance
            item_amount = bill.balance_amount

            # Create item
            item = PaymentBatchItem.objects.create(
                batch=locked_batch,
                purchase_bill=bill,
                supplier=bill.supplier,
                supplier_bank_account=primary_account,
                amount=item_amount,
                status="Pending",
            )

            # Snapshot and encrypt beneficiary details using row-bound AAD
            snapshot_item_beneficiary(
                item=item,
                raw_account_number=primary_account.account_number,
                beneficiary_name=primary_account.beneficiary_name,
                ifsc_code=primary_account.ifsc_code,
                commit=True,
                env_override=env_override,
            )

            created_items.append(item)

        # Recalculate totals
        locked_batch.recalculate_totals()
        locked_batch.save(update_fields=["total_amount", "item_count", "updated_at"])

        # Atomic Audit Trail
        AuditLog.objects.create(
            user=user,
            user_name=getattr(user, "name", None) or getattr(user, "email", "System"),
            action="Allocate",
            module="Accounting",
            record=locked_batch.batch_number,
            description=(
                f"Allocated {len(created_items)} bills to batch {locked_batch.batch_number} "
                f"totaling INR {locked_batch.total_amount:.2f}."
            ),
        )

    return created_items


# ==============================================================================
# Lifecycle State Transitions (Submit, Approve, Reject, Cancel, Recall)
# ==============================================================================


def submit_batch_for_approval(
    batch_id: int,
    user: AbstractBaseUser | None = None,
) -> PaymentBatch:
    """
    Submits a Draft payment batch for management approval.
    Transitions status: 'Draft' -> 'Pending Approval'.
    """
    with transaction.atomic():
        batch = PaymentBatch.objects.select_for_update().get(id=batch_id)

        if batch.status != "Draft":
            raise PaymentLifecycleError(
                f"Cannot submit batch {batch.batch_number} for approval in status '{batch.status}'. "
                "Only 'Draft' batches can be submitted."
            )

        active_items = batch.items.filter(status="Pending")
        if not active_items.exists():
            raise PaymentLifecycleError(
                f"Cannot submit batch {batch.batch_number}: no active payment items in batch."
            )

        batch.status = "Pending Approval"
        batch.save(update_fields=["status", "updated_at"])

        AuditLog.objects.create(
            user=user,
            user_name=getattr(user, "name", None) or getattr(user, "email", "System"),
            action="Submit",
            module="Accounting",
            record=batch.batch_number,
            description=f"Submitted payment batch {batch.batch_number} for approval with {batch.item_count} items.",
        )

        return batch


def approve_payment_batch(
    batch_id: int,
    user: AbstractBaseUser,
) -> PaymentBatch:
    """
    Approves a submitted payment batch.
    Transitions status: 'Pending Approval' -> 'Approved'.

    MANDATORY MAKER-CHECKER SECURITY CONTROL:
    The user who created the batch (batch.created_by) must NEVER approve it.
    Superusers are STRICTLY BARRED from self-approval.
    """
    if not user or not user.is_authenticated:
        raise PaymentLifecycleError("Authentication required for batch approval.")

    with transaction.atomic():
        batch = PaymentBatch.objects.select_for_update().get(id=batch_id)

        if batch.status != "Pending Approval":
            raise PaymentLifecycleError(
                f"Cannot approve batch {batch.batch_number} in status '{batch.status}'. "
                "Only 'Pending Approval' batches can be approved."
            )

        # Maker-Checker Enforcement (No superuser bypass permitted)
        if batch.created_by_id and batch.created_by_id == user.id:
            raise PaymentLifecycleError(
                "Maker-checker violation: The user who created this payment batch cannot approve it. "
                "Independent approval is required."
            )

        batch.status = "Approved"
        batch.approved_by = user
        batch.approved_at = timezone.now()
        batch.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])

        AuditLog.objects.create(
            user=user,
            user_name=getattr(user, "name", None) or getattr(user, "email", "System"),
            action="Approve",
            module="Accounting",
            record=batch.batch_number,
            description=(
                f"Approved payment batch {batch.batch_number} containing {batch.item_count} items "
                f"totaling INR {batch.total_amount:.2f}."
            ),
        )

        return batch


def reject_payment_batch(
    batch_id: int,
    user: AbstractBaseUser,
    reason: str,
) -> PaymentBatch:
    """
    Rejects a submitted payment batch with a mandatory recorded reason.
    Transitions batch: 'Pending Approval' -> 'Rejected'.
    Transitions child items: 'Pending' -> 'Rejected' (releases bill reservations).

    MANDATORY MAKER-CHECKER SECURITY CONTROL:
    The user who created the batch cannot act as the reviewer to reject it.
    Superusers are STRICTLY BARRED from self-review.
    """
    if not user or not user.is_authenticated:
        raise PaymentLifecycleError("Authentication required for batch rejection.")

    cleaned_reason = (reason or "").strip()
    if len(cleaned_reason) < 5:
        raise PaymentLifecycleError("A mandatory rejection reason of at least 5 characters is required.")

    with transaction.atomic():
        batch = PaymentBatch.objects.select_for_update().get(id=batch_id)

        if batch.status != "Pending Approval":
            raise PaymentLifecycleError(
                f"Cannot reject batch {batch.batch_number} in status '{batch.status}'. "
                "Only 'Pending Approval' batches can be rejected."
            )

        # Maker-Checker Enforcement
        if batch.created_by_id and batch.created_by_id == user.id:
            raise PaymentLifecycleError(
                "Maker-checker violation: The creator of this payment batch cannot reject it as checker."
            )

        # Release reservations for pending items
        batch.items.filter(status="Pending").update(
            status="Rejected",
            failure_reason=f"Batch rejected: {cleaned_reason}",
        )

        batch.status = "Rejected"
        batch.notes = f"{batch.notes}\n[Rejected by {user}]: {cleaned_reason}".strip()
        batch.recalculate_totals()
        batch.save(update_fields=["status", "notes", "total_amount", "item_count", "updated_at"])

        AuditLog.objects.create(
            user=user,
            user_name=getattr(user, "name", None) or getattr(user, "email", "System"),
            action="Reject",
            module="Accounting",
            record=batch.batch_number,
            description=f"Rejected payment batch {batch.batch_number}. Reason: {cleaned_reason}",
        )

        return batch


def cancel_payment_batch(
    batch_id: int,
    user: AbstractBaseUser | None = None,
    reason: str = "",
) -> PaymentBatch:
    """
    Cancels a Draft, Submitted, or Approved payment batch PRIOR to file export.
    Transitions batch: -> 'Cancelled'.
    Transitions child items: 'Pending' -> 'Cancelled' (releases bill reservations).

    Post-Export Safety Invariant:
    If a batch was already exported (export_count > 0 or status in ['Exported', 'Processing', 'Settled']),
    standard cancellation is strictly rejected. Post-export cancellation requires formal recall.
    """
    with transaction.atomic():
        batch = PaymentBatch.objects.select_for_update().get(id=batch_id)

        # Post-export guard
        if batch.export_count > 0 or batch.status in ["Exported", "Processing", "Settled", "Partially Settled"]:
            raise PaymentLifecycleError(
                f"Cannot cancel batch {batch.batch_number}: batch has already been exported or sent to bank. "
                "Use verified bank recall protocol with authoritative bank confirmation reference."
            )

        if batch.status in ["Cancelled", "Rejected", "Failed"]:
            raise PaymentLifecycleError(
                f"Batch {batch.batch_number} is already in terminal status '{batch.status}'."
            )

        # Release reservations for items
        batch.items.filter(status="Pending").update(status="Cancelled")

        cleaned_reason = (reason or "").strip()
        batch.status = "Cancelled"
        if cleaned_reason:
            batch.notes = f"{batch.notes}\n[Cancelled]: {cleaned_reason}".strip()
        batch.recalculate_totals()
        batch.save(update_fields=["status", "notes", "total_amount", "item_count", "updated_at"])

        AuditLog.objects.create(
            user=user,
            user_name=getattr(user, "name", None) or getattr(user, "email", "System"),
            action="Cancel",
            module="Accounting",
            record=batch.batch_number,
            description=f"Cancelled pre-export payment batch {batch.batch_number}. {cleaned_reason}".strip(),
        )

        return batch


def recall_exported_batch(
    batch_id: int,
    user: AbstractBaseUser,
    bank_reference: str,
    recall_reason: str,
) -> PaymentBatch:
    """
    Processes a verified post-export bank recall.
    Requires:
    1. Batch must be in 'Exported' or 'Processing' status.
    2. Non-empty corporate bank confirmation reference and documented justification.
    3. Strictly blocks recall if ANY payment item is already confirmed 'Paid' by the bank.
    4. Transitions batch to 'Recalled' and contained Exported/Processing items to 'Cancelled'.
    5. Retains 'Unknown' items frozen; does not release unverified reservations indiscriminately.
    """
    if not user or not user.is_authenticated:
        raise PaymentLifecycleError("Authentication required for post-export recall.")

    ref = (bank_reference or "").strip()
    reason = (recall_reason or "").strip()

    if not ref:
        raise PaymentLifecycleError("Authoritative corporate bank confirmation reference is mandatory for recall.")
    if len(reason) < 10:
        raise PaymentLifecycleError("A detailed recall justification of at least 10 characters is mandatory.")

    with transaction.atomic():
        batch = PaymentBatch.objects.select_for_update().get(id=batch_id)

        if batch.status not in ["Exported", "Processing"]:
            raise PaymentLifecycleError(
                f"Cannot recall batch {batch.batch_number} in status '{batch.status}'. "
                "Only 'Exported' or 'Processing' batches can be recalled."
            )

        # Strict Paid guard: never reopen liabilities already paid
        paid_items = batch.items.filter(status="Paid")
        if paid_items.exists():
            raise PaymentLifecycleError(
                f"Cannot recall batch {batch.batch_number}: {paid_items.count()} items are already "
                "confirmed Paid by the bank clearinghouse."
            )

        # Release reservations only for items in Exported or Processing state.
        # Note: If an item is in 'Unknown', it is NOT released to prevent double payment.
        batch.items.filter(status__in=["Exported", "Processing"]).update(
            status="Cancelled",
            failure_reason=f"Recalled per bank ref {ref}: {reason}",
        )

        batch.status = "Recalled"
        batch.recalled_by = user
        batch.recalled_at = timezone.now()
        batch.bank_reference = ref
        batch.recall_reason = reason
        batch.recalculate_totals()
        batch.save(
            update_fields=[
                "status",
                "recalled_by",
                "recalled_at",
                "bank_reference",
                "recall_reason",
                "total_amount",
                "item_count",
                "updated_at",
            ]
        )

        AuditLog.objects.create(
            user=user,
            user_name=getattr(user, "name", None) or getattr(user, "email", "System"),
            action="Recall",
            module="Accounting",
            record=batch.batch_number,
            description=(
                f"Recalled exported batch {batch.batch_number} per bank reference {ref}. "
                f"Reason: {reason}"
            ),
        )

        return batch


def invalidate_approval_for_modifications(
    batch: PaymentBatch | int,
    user: AbstractBaseUser | None = None,
    modification_reason: str = "",
) -> PaymentBatch:
    """
    Invalidates an existing 'Approved' status when items or amounts are changed,
    forcing the batch back to 'Draft' and requiring maker-checker re-approval.
    """
    batch_id = batch.id if hasattr(batch, "id") else batch

    with transaction.atomic():
        batch_obj = PaymentBatch.objects.select_for_update().get(id=batch_id)

        if batch_obj.status == "Approved":
            batch_obj.status = "Draft"
            batch_obj.approved_by = None
            batch_obj.approved_at = None
            batch_obj.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])

            AuditLog.objects.create(
                user=user,
                user_name=getattr(user, "name", None) or getattr(user, "email", "System"),
                action="InvalidateApproval",
                module="Accounting",
                record=batch_obj.batch_number,
                description=(
                    f"Invalidated approval for batch {batch_obj.batch_number} due to modifications. "
                    f"Batch reverted to Draft. {modification_reason}".strip()
                ),
            )

        if isinstance(batch, PaymentBatch):
            batch.status = batch_obj.status
            batch.approved_by = batch_obj.approved_by
            batch.approved_at = batch_obj.approved_at

        return batch_obj


# ==============================================================================
# Payment Export & Response Reconciliation Engine (Phase B Step B4)
# ==============================================================================


def export_payment_batch(
    batch_id: int,
    user: AbstractBaseUser | None = None,
    env_override: dict[str, str] | None = None,
) -> tuple[PaymentBatch, list[dict[str, Any]]]:
    """
    Executes authorized bank payment file data generation for an Approved batch.
    Phase B Step B4: Bank Payment Export Foundation.

    Invariants:
    1. Batch must be in 'Approved' status (or 'Exported' for idempotent re-download).
    2. Batch creator cannot self-approve; approval must have been granted by an independent checker.
    3. Exporting does NOT mark payment items 'Paid'. Items transition from 'Pending' to 'Exported'.
    4. Decrypts beneficiary account using B2 AES-256-GCM authenticated helper (row-bound AAD).
    5. Fails closed if audit creation fails or any item decryption fails.
    6. Does NOT expose decrypted account numbers in audit logs or exceptions.
    7. Atomically increments export_count and records exported_at / exported_by.
    """
    with transaction.atomic():
        locked_batch = PaymentBatch.objects.select_for_update().get(id=batch_id)

        # Batch status validation: must be Approved or Exported
        if locked_batch.status not in ["Approved", "Exported"]:
            raise PaymentLifecycleError(
                f"Cannot export batch {locked_batch.batch_number} in status '{locked_batch.status}'. "
                "Only 'Approved' batches can be exported."
            )

        # Totals and item count integrity
        locked_batch.recalculate_totals()
        if locked_batch.item_count == 0 or locked_batch.total_amount <= Decimal("0.00"):
            raise PaymentLifecycleError(
                f"Cannot export batch {locked_batch.batch_number}: batch has no active items or zero total amount."
            )

        # Lock items deterministically
        locked_items = list(
            locked_batch.items.select_for_update().order_by("id")
        )

        export_payloads: list[dict[str, Any]] = []

        for item in locked_items:
            # Exclude rejected or cancelled items
            if item.status in ["Rejected", "Cancelled"]:
                continue

            # Decrypt payload using B2 helper
            payload = build_payment_item_export_payload(item, env_override=env_override)
            export_payloads.append(payload)

            # Transition pending item to Exported
            if item.status == "Pending":
                item.status = "Exported"
                item.save(update_fields=["status", "updated_at"])

        if not export_payloads:
            raise PaymentLifecycleError(
                f"Cannot export batch {locked_batch.batch_number}: no eligible payment items found."
            )

        # Batch lifecycle transition
        if locked_batch.status == "Approved":
            locked_batch.status = "Exported"

        locked_batch.exported_by = user
        locked_batch.exported_at = timezone.now()
        locked_batch.export_count += 1
        locked_batch.save(
            update_fields=[
                "status",
                "exported_by",
                "exported_at",
                "export_count",
                "total_amount",
                "item_count",
                "updated_at",
            ]
        )

        # Fail-closed atomic audit trail (NO decrypted account numbers or secrets)
        AuditLog.objects.create(
            user=user,
            user_name=getattr(user, "name", None) or getattr(user, "email", "System"),
            action="Export",
            module="Accounting",
            record=locked_batch.batch_number,
            description=(
                f"Exported payment batch {locked_batch.batch_number} (run #{locked_batch.export_count}) "
                f"with {len(export_payloads)} items totaling INR {locked_batch.total_amount:.2f}."
            ),
        )

        return locked_batch, export_payloads


def reconcile_payment_batch_responses(
    batch_id: int,
    response_records: list[dict[str, Any]],
    user: AbstractBaseUser | None = None,
) -> dict[str, Any]:
    """
    Processes bank response records for an exported batch.
    Phase B Step B4: Response Matching & Reconciliation Foundation.

    Invariants:
    1. Batch must be in 'Exported', 'Processing', or 'Partially Settled' status.
    2. Response records must match valid PaymentBatchItems belonging to THIS batch.
    3. Rejects malformed or duplicate response records in the same request.
    4. Uniqueness of bank_utr: UTR cannot be registered to any other payment instruction.
    5. Deduplication: Idempotent re-confirmations are detected; conflicting outcomes on Paid items are blocked.
    6. Status handling:
       - 'Paid': transitions item to 'Paid', sets bank_utr_number, settled_at. Retains reservation.
       - 'Failed': transitions item to 'Failed', sets failure_reason. Releases reservation.
       - 'Unknown': transitions item to 'Unknown', sets failure_reason. Retains reservation.
    7. Safeguards:
       - NEVER marks unmatched records as paid.
       - Non-posting: Does NOT post General Ledger entries and does NOT alter PurchaseBill balances.
    8. Fail-closed: Entire transaction rolls back if audit log or any update fails.
    """
    if not response_records:
        raise PaymentLifecycleError("No response records provided for reconciliation.")

    with transaction.atomic():
        locked_batch = PaymentBatch.objects.select_for_update().get(id=batch_id)

        if locked_batch.status not in ["Exported", "Processing", "Partially Settled"]:
            raise PaymentLifecycleError(
                f"Cannot reconcile batch {locked_batch.batch_number} in status '{locked_batch.status}'. "
                "Only 'Exported', 'Processing', or 'Partially Settled' batches can be reconciled."
            )

        # Lock all items belonging to this batch
        batch_items = {
            item.instruction_reference: item
            for item in locked_batch.items.select_for_update().order_by("id")
        }

        # Check for duplicate instruction references in input payload
        seen_refs = set()
        for rec in response_records:
            ref = str(rec.get("instruction_reference") or "").strip()
            if not ref:
                raise PaymentLifecycleError("Instruction reference is missing in bank response record.")
            if ref in seen_refs:
                raise PaymentLifecycleError(f"Duplicate instruction reference '{ref}' in bank response payload.")
            seen_refs.add(ref)

        results = {
            "processed": 0,
            "paid": 0,
            "failed": 0,
            "unknown": 0,
            "duplicates": 0,
        }

        for record in response_records:
            ref = str(record.get("instruction_reference") or "").strip()
            raw_status = str(record.get("status") or "").strip()

            if ref not in batch_items:
                raise PaymentLifecycleError(
                    f"Instruction reference '{ref}' does not match any item in batch {locked_batch.batch_number}."
                )

            item = batch_items[ref]

            # Normalize status
            norm_status = raw_status.upper()
            if norm_status in ["PAID", "SUCCESS", "SETTLED"]:
                target_status = "Paid"
            elif norm_status in ["FAILED", "REJECT", "REJECTED"]:
                target_status = "Failed"
            elif norm_status in ["UNKNOWN", "IN_PROGRESS", "PENDING"]:
                target_status = "Unknown"
            else:
                raise PaymentLifecycleError(
                    f"Unsupported bank response status '{raw_status}' on instruction {ref}."
                )

            if target_status == "Paid":
                bank_utr = str(record.get("bank_utr") or "").strip()
                if not bank_utr:
                    raise PaymentLifecycleError(
                        f"Bank UTR is mandatory for Paid outcome on instruction {ref}."
                    )

                # Cross-system UTR uniqueness check
                existing_utr = (
                    PaymentBatchItem.objects.filter(bank_utr_number=bank_utr)
                    .exclude(id=item.id)
                    .select_related("batch")
                    .first()
                )
                if existing_utr:
                    raise PaymentLifecycleError(
                        f"Bank UTR '{bank_utr}' has already been registered on payment instruction "
                        f"'{existing_utr.instruction_reference}' (Batch: {existing_utr.batch.batch_number})."
                    )

                # Check if item is already Paid
                if item.status == "Paid":
                    if item.bank_utr_number == bank_utr:
                        # Idempotent re-confirmation
                        results["duplicates"] += 1
                        continue
                    else:
                        raise PaymentLifecycleError(
                            f"Instruction '{ref}' already confirmed Paid with different UTR "
                            f"'{item.bank_utr_number}'. Conflicting UTR '{bank_utr}' rejected."
                        )

                settled_at_val = record.get("settled_at")
                if isinstance(settled_at_val, str):
                    settled_at = parse_datetime(settled_at_val) or timezone.now()
                elif isinstance(settled_at_val, datetime):
                    settled_at = settled_at_val
                else:
                    settled_at = timezone.now()

                item.status = "Paid"
                item.bank_utr_number = bank_utr
                item.settled_at = settled_at
                item.failure_reason = ""
                item.save(update_fields=["status", "bank_utr_number", "settled_at", "failure_reason", "updated_at"])
                results["paid"] += 1

            elif target_status == "Failed":
                # Strict Paid protection: Never overwrite Paid with Failed
                if item.status == "Paid":
                    raise PaymentLifecycleError(
                        f"Conflicting bank response: Cannot overwrite confirmed Paid status on "
                        f"instruction '{ref}' with Failed outcome."
                    )

                if item.status == "Failed":
                    results["duplicates"] += 1
                    continue

                reason = str(record.get("failure_reason") or "Payment rejected by bank clearinghouse").strip()
                item.status = "Failed"
                item.failure_reason = reason
                item.save(update_fields=["status", "failure_reason", "updated_at"])
                results["failed"] += 1

            elif target_status == "Unknown":
                if item.status == "Paid":
                    raise PaymentLifecycleError(
                        f"Cannot demote confirmed Paid status on instruction '{ref}' to Unknown."
                    )

                reason = str(record.get("failure_reason") or "Bank outcome pending clarification/investigation").strip()
                item.status = "Unknown"
                item.failure_reason = reason
                item.save(update_fields=["status", "failure_reason", "updated_at"])
                results["unknown"] += 1

            results["processed"] += 1

        # Determine batch status from child items
        total_items = locked_batch.items.count()
        paid_count = locked_batch.items.filter(status="Paid").count()
        failed_count = locked_batch.items.filter(status="Failed").count()
        unknown_count = locked_batch.items.filter(status="Unknown").count()
        pending_or_exported = locked_batch.items.filter(status__in=["Exported", "Processing", "Pending"]).count()

        if paid_count == total_items:
            locked_batch.status = "Settled"
        elif paid_count > 0:
            locked_batch.status = "Partially Settled"
        elif failed_count == total_items:
            locked_batch.status = "Failed"
        elif pending_or_exported > 0 or unknown_count > 0:
            locked_batch.status = "Processing"

        locked_batch.recalculate_totals()
        locked_batch.save(update_fields=["status", "total_amount", "item_count", "updated_at"])

        # Fail-closed atomic audit trail
        AuditLog.objects.create(
            user=user,
            user_name=getattr(user, "name", None) or getattr(user, "email", "System"),
            action="Reconcile",
            module="Accounting",
            record=locked_batch.batch_number,
            description=(
                f"Reconciled {results['processed']} items for batch {locked_batch.batch_number}: "
                f"{results['paid']} Paid, {results['failed']} Failed, {results['unknown']} Unknown, "
                f"{results['duplicates']} duplicates. Batch status: {locked_batch.status}."
            ),
        )

        return results


# ==============================================================================
# General Ledger Auto-Posting Services (Sales & Payments)
# ==============================================================================


def get_or_create_financial_period(t_date, branch=None):
    """
    Retrieves or establishes a valid, open FiscalYear and unlocked AccountingPeriod
    for the specified transaction date. Refuses closed FiscalYears or locked periods.
    """
    import calendar
    from datetime import date as dt_date
    from django.core.exceptions import ValidationError

    if isinstance(t_date, str):
        from datetime import datetime
        t_date = datetime.strptime(t_date, "%Y-%m-%d").date()

    fy = FiscalYear.objects.filter(
        start_date__lte=t_date, end_date__gte=t_date
    ).order_by("-is_active", "-id").first()
    if fy and fy.is_closed:
        raise ValidationError(f"Fiscal year '{fy.code}' is closed. Reopen it before posting to {t_date}.")
    if not fy:
        start_year = t_date.year if t_date.month >= 4 else t_date.year - 1
        fy, _ = FiscalYear.objects.get_or_create(
            code=f"FY{start_year}-{str(start_year + 1)[-2:]}",
            defaults={
                "name": f"Financial Year {start_year}-{start_year + 1}",
                "start_date": dt_date(start_year, 4, 1),
                "end_date": dt_date(start_year + 1, 3, 31),
                "is_closed": False,
            },
        )
        if fy.is_closed:
            raise ValidationError(f"Fiscal year '{fy.code}' is closed.")
        fy_start = fy.start_date if isinstance(fy.start_date, dt_date) else dt_date.fromisoformat(str(fy.start_date))
    else:
        fy_start = fy.start_date if isinstance(fy.start_date, dt_date) else dt_date.fromisoformat(str(fy.start_date))

    period = AccountingPeriod.objects.filter(
        fiscal_year=fy, start_date__lte=t_date, end_date__gte=t_date
    ).first()
    if period and period.is_locked:
        raise ValidationError(f"Accounting period '{period.name}' is locked. Unlock it before posting to {t_date}.")
    if not period:
        from datetime import timedelta

        month_start = dt_date(t_date.year, t_date.month, 1)
        next_period = (
            AccountingPeriod.objects.filter(fiscal_year=fy, start_date__gt=month_start)
            .order_by("start_date")
            .first()
        )
        fy_end = fy.end_date if isinstance(fy.end_date, dt_date) else dt_date.fromisoformat(str(fy.end_date))
        period_end = min(fy_end, next_period.start_date - timedelta(days=1)) if next_period else fy_end
        if period_end < month_start:
            period_end = month_start
        p_num = t_date.month
        if AccountingPeriod.objects.filter(fiscal_year=fy, period_number=p_num).exists():
            used = set(AccountingPeriod.objects.filter(fiscal_year=fy).values_list("period_number", flat=True))
            p_num = max(used, default=0) + 1
        period, _ = AccountingPeriod.objects.get_or_create(
            fiscal_year=fy,
            period_number=p_num,
            defaults={
                "name": t_date.strftime("%b-%Y"),
                "start_date": month_start,
                "end_date": period_end,
                "is_locked": False,
            },
        )
        if period.is_locked:
            raise ValidationError(f"Accounting period '{period.name}' is locked.")
    return fy, period


def get_or_create_gl_account(code: str, name: str, account_type: str) -> Account:
    """
    Retrieves an existing leaf GL Account by code, or creates it if missing.
    Ensures active status and non-group status.
    """
    account = Account.objects.filter(code=code).first()
    if not account:
        account = Account.objects.create(
            code=code,
            name=name,
            account_type=account_type,
            is_group=False,
            is_active=True,
        )
    return account


def post_sales_invoice_to_gl(invoice, user=None) -> JournalEntry | None:
    """
    Automatically creates and posts a General Ledger JournalEntry for a confirmed SalesInvoice.
    Debit: Accounts Receivable / Sundry Debtors (1130) [Total Invoice Amount]
    Credit: Sales Revenue (4100 / 4110) [Taxable Amount]
    Credit: GST Output Payable (2120) [Tax Amount] (or CGST, SGST, IGST)
    Guaranteed idempotent via idempotency_key = f"SALES-INV-{invoice.id}".
    """
    if invoice.total_amount <= Decimal("0.00"):
        return None

    idempotency_key = f"SALES-INV-{invoice.id}"
    existing = JournalEntry.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        return existing

    with transaction.atomic():
        t_date = invoice.invoice_date or timezone.localdate()
        branch = invoice.branch
        fy, period = get_or_create_financial_period(t_date, branch)

        # Retrieve or create leaf Chart of Accounts
        debtors_acct = get_or_create_gl_account("1130", "Sundry Debtors", "Assets")
        is_interstate = (invoice.igst_amount or Decimal("0.00")) > Decimal("0.00")
        sales_code = "4110" if is_interstate else "4100"
        sales_name = "Sales — Interstate" if is_interstate else "Sales — Kerala"
        sales_acct = get_or_create_gl_account(sales_code, sales_name, "Income")

        entry_number = FinanceSequence.next_code("SLS")
        entry = JournalEntry.objects.create(
            entry_number=entry_number,
            entry_type="Sales",
            date=t_date,
            fiscal_year=fy,
            accounting_period=period,
            status="Draft",
            narration=f"Auto-posted Sales Invoice {invoice.code} for {invoice.customer.name}",
            source_document_type="SalesInvoice",
            source_document_id=invoice.id,
            idempotency_key=idempotency_key,
            branch=branch,
        )

        line_num = 1
        # Debit Debtors for Total Amount
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=line_num,
            account=debtors_acct,
            debit_amount=invoice.total_amount,
            credit_amount=Decimal("0.00"),
            description=f"Invoice {invoice.code} receivable",
        )
        line_num += 1

        # Credit Sales for Taxable Amount
        taxable = invoice.taxable_amount or (invoice.total_amount - (invoice.tax_amount or Decimal("0.00")))
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=line_num,
            account=sales_acct,
            debit_amount=Decimal("0.00"),
            credit_amount=taxable,
            description=f"Sales revenue from {invoice.code}",
        )
        line_num += 1

        # Tax lines
        tax_total = invoice.tax_amount or Decimal("0.00")
        cgst = invoice.cgst_amount or Decimal("0.00")
        sgst = invoice.sgst_amount or Decimal("0.00")
        igst = invoice.igst_amount or Decimal("0.00")
        posted_tax = Decimal("0.00")

        if cgst > Decimal("0.00") or sgst > Decimal("0.00") or igst > Decimal("0.00"):
            if is_interstate and igst > Decimal("0.00"):
                igst_acct = get_or_create_gl_account("2120", "GST Output Payable", "Liabilities")
                JournalEntryLine.objects.create(
                    journal_entry=entry,
                    line_number=line_num,
                    account=igst_acct,
                    debit_amount=Decimal("0.00"),
                    credit_amount=igst,
                    description=f"Output IGST on {invoice.code}",
                )
                line_num += 1
                posted_tax += igst
            else:
                if cgst > Decimal("0.00"):
                    cgst_acct = get_or_create_gl_account("2120", "GST Output Payable", "Liabilities")
                    JournalEntryLine.objects.create(
                        journal_entry=entry,
                        line_number=line_num,
                        account=cgst_acct,
                        debit_amount=Decimal("0.00"),
                        credit_amount=cgst,
                        description=f"Output CGST on {invoice.code}",
                    )
                    line_num += 1
                    posted_tax += cgst
                if sgst > Decimal("0.00"):
                    sgst_acct = get_or_create_gl_account("2120", "GST Output Payable", "Liabilities")
                    JournalEntryLine.objects.create(
                        journal_entry=entry,
                        line_number=line_num,
                        account=sgst_acct,
                        debit_amount=Decimal("0.00"),
                        credit_amount=sgst,
                        description=f"Output SGST on {invoice.code}",
                    )
                    line_num += 1
                    posted_tax += sgst
        elif tax_total > Decimal("0.00"):
            gst_acct = get_or_create_gl_account("2120", "GST Output Payable", "Liabilities")
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_num,
                account=gst_acct,
                debit_amount=Decimal("0.00"),
                credit_amount=tax_total,
                description=f"Output GST on {invoice.code}",
            )
            line_num += 1
            posted_tax += tax_total

        # Dedicated Round Off GL line when invoice total is rounded from line totals (< 1.00 INR)
        round_off = (invoice.total_amount or Decimal("0.00")) - (taxable + posted_tax)
        if round_off != Decimal("0.00") and abs(round_off) < Decimal("1.00"):
            round_off_acct = get_or_create_gl_account("5290", "Round Off", "Expenses")
            if round_off > Decimal("0.00"):
                JournalEntryLine.objects.create(
                    journal_entry=entry,
                    line_number=line_num,
                    account=round_off_acct,
                    debit_amount=Decimal("0.00"),
                    credit_amount=round_off,
                    description=f"Round off adjustment on {invoice.code}",
                )
            else:
                JournalEntryLine.objects.create(
                    journal_entry=entry,
                    line_number=line_num,
                    account=round_off_acct,
                    debit_amount=abs(round_off),
                    credit_amount=Decimal("0.00"),
                    description=f"Round off adjustment on {invoice.code}",
                )
            line_num += 1

        # Small sub-paise multi-line tax rounding tolerance fallback
        diff = entry.total_debit - entry.total_credit
        if diff != Decimal("0.00") and abs(diff) <= Decimal("0.05"):
            sales_line = entry.lines.filter(account=sales_acct).first()
            if sales_line:
                sales_line.credit_amount += diff
                sales_line.save(update_fields=["credit_amount"])

        entry.post(user=user)
        return entry


def post_customer_payment_to_gl(payment, user=None) -> JournalEntry | None:
    """
    Automatically creates and posts a General Ledger JournalEntry for a cleared CustomerPayment.
    Debit: Bank Accounts (1120) or Cash in Hand (1110) [Payment Amount]
    Credit: Accounts Receivable / Sundry Debtors (1130) [Payment Amount]
    Guaranteed idempotent via idempotency_key = f"CUST-PAY-{payment.id}".
    """
    if payment.amount <= Decimal("0.00") or payment.status != "Cleared":
        return None

    idempotency_key = f"CUST-PAY-{payment.id}"
    existing = JournalEntry.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        return existing

    with transaction.atomic():
        t_date = payment.payment_date or timezone.localdate()
        branch = getattr(payment.invoice, "branch", None) or getattr(payment.customer, "branch", None)
        fy, period = get_or_create_financial_period(t_date, branch)

        # Determine Cash vs specific BankAccount GL vs generic Bank Accounts (1120)
        if payment.payment_mode == "Cash":
            cash_obj = CashAccount.objects.select_related("gl_account").filter(is_active=True, gl_account__isnull=False).first()
            asset_acct = cash_obj.gl_account if cash_obj and cash_obj.gl_account else get_or_create_gl_account("1110", "Cash in Hand", "Assets")
        elif getattr(payment, "bank_account", None) is not None and getattr(payment.bank_account, "gl_account", None) is not None:
            asset_acct = payment.bank_account.gl_account
        else:
            asset_acct = get_or_create_gl_account("1120", "Bank Accounts", "Assets")

        debtors_acct = get_or_create_gl_account("1130", "Sundry Debtors", "Assets")

        entry_number = FinanceSequence.next_code("RCT")
        inv_code = payment.invoice.code if payment.invoice else "Direct"
        entry = JournalEntry.objects.create(
            entry_number=entry_number,
            entry_type="Receipt",
            date=t_date,
            fiscal_year=fy,
            accounting_period=period,
            status="Draft",
            narration=f"Payment received {payment.code} ({payment.payment_mode}) from {payment.customer.name} for {inv_code}",
            source_document_type="CustomerPayment",
            source_document_id=payment.id,
            idempotency_key=idempotency_key,
            branch=branch,
        )

        # Debit Cash/Bank
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=asset_acct,
            debit_amount=payment.amount,
            credit_amount=Decimal("0.00"),
            description=f"Received via {payment.payment_mode} ref:{payment.reference_number or payment.code}",
        )

        # Credit Debtors
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=debtors_acct,
            debit_amount=Decimal("0.00"),
            credit_amount=payment.amount,
            description=f"Customer balance credit for {payment.customer.name}",
        )

        entry.post(user=user)
        return entry


def post_purchase_bill_to_gl(bill, user=None) -> JournalEntry | None:
    """
    Automatically creates and posts a General Ledger JournalEntry for a confirmed PurchaseBill.
    Debit: Purchases / Raw Material Expense (5100) [Taxable Amount]
    Debit: GST Input Tax (1150) [Tax Amount] (or CGST, SGST, IGST)
    Credit: Accounts Payable / Sundry Creditors (2110) [Total Bill Amount]
    Guaranteed idempotent via idempotency_key = f"PURCHASE-BILL-{bill.id}".
    """
    if bill.total_amount <= Decimal("0.00"):
        return None

    idempotency_key = f"PURCHASE-BILL-{bill.id}"
    existing = JournalEntry.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        return existing

    with transaction.atomic():
        t_date = bill.bill_date or timezone.localdate()
        branch = bill.branch
        fy, period = get_or_create_financial_period(t_date, branch)

        # Retrieve or create leaf Chart of Accounts
        creditors_acct = get_or_create_gl_account("2110", "Sundry Creditors", "Liabilities")
        is_interstate = (bill.igst_amount or Decimal("0.00")) > Decimal("0.00")
        purchase_acct = get_or_create_gl_account("5100", "Purchases", "Expenses")

        entry_number = FinanceSequence.next_code("PUR")
        entry = JournalEntry.objects.create(
            entry_number=entry_number,
            entry_type="Purchase",
            date=t_date,
            fiscal_year=fy,
            accounting_period=period,
            status="Draft",
            narration=f"Auto-posted Purchase Bill {bill.code} from {bill.supplier.name}",
            source_document_type="PurchaseBill",
            source_document_id=bill.id,
            idempotency_key=idempotency_key,
            branch=branch,
        )

        line_num = 1
        # Debit Purchases for Taxable Amount
        taxable = bill.taxable_amount or (bill.total_amount - (bill.tax_amount or Decimal("0.00")))
        purchase_line = JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=line_num,
            account=purchase_acct,
            debit_amount=taxable,
            credit_amount=Decimal("0.00"),
            description=f"Purchase expense from bill {bill.code}",
        )
        line_num += 1

        # Tax lines (Input Tax)
        tax_total = bill.tax_amount or Decimal("0.00")
        cgst = bill.cgst_amount or Decimal("0.00")
        sgst = bill.sgst_amount or Decimal("0.00")
        igst = bill.igst_amount or Decimal("0.00")
        if not gst_registered() and tax_total > Decimal("0.00"):
            # Without a GST registration input tax cannot be claimed, so it is part of the cost
            purchase_line.debit_amount = taxable + tax_total
            purchase_line.save(update_fields=["debit_amount"])
            tax_total = cgst = sgst = igst = Decimal("0.00")

        if cgst > Decimal("0.00") or sgst > Decimal("0.00") or igst > Decimal("0.00"):
            if is_interstate and igst > Decimal("0.00"):
                igst_acct = get_or_create_gl_account("1150", "GST Input Tax", "Assets")
                JournalEntryLine.objects.create(
                    journal_entry=entry,
                    line_number=line_num,
                    account=igst_acct,
                    debit_amount=igst,
                    credit_amount=Decimal("0.00"),
                    description=f"Input IGST on bill {bill.code}",
                )
                line_num += 1
            else:
                if cgst > Decimal("0.00"):
                    cgst_acct = get_or_create_gl_account("1150", "GST Input Tax", "Assets")
                    JournalEntryLine.objects.create(
                        journal_entry=entry,
                        line_number=line_num,
                        account=cgst_acct,
                        debit_amount=cgst,
                        credit_amount=Decimal("0.00"),
                        description=f"Input CGST on bill {bill.code}",
                    )
                    line_num += 1
                if sgst > Decimal("0.00"):
                    sgst_acct = get_or_create_gl_account("1150", "GST Input Tax", "Assets")
                    JournalEntryLine.objects.create(
                        journal_entry=entry,
                        line_number=line_num,
                        account=sgst_acct,
                        debit_amount=sgst,
                        credit_amount=Decimal("0.00"),
                        description=f"Input SGST on bill {bill.code}",
                    )
                    line_num += 1
        elif tax_total > Decimal("0.00"):
            gst_acct = get_or_create_gl_account("1150", "GST Input Tax", "Assets")
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_num,
                account=gst_acct,
                debit_amount=tax_total,
                credit_amount=Decimal("0.00"),
                description=f"Input GST on bill {bill.code}",
            )
            line_num += 1

        # Credit Sundry Creditors for Total Amount
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=line_num,
            account=creditors_acct,
            debit_amount=Decimal("0.00"),
            credit_amount=bill.total_amount,
            description=f"Vendor payable to {bill.supplier.name} for bill {bill.code}",
        )

        # Balance rounding adjustment
        diff = entry.total_debit - entry.total_credit
        if diff != Decimal("0.00") and abs(diff) <= Decimal("0.05"):
            purchase_line.debit_amount -= diff
            purchase_line.save(update_fields=["debit_amount"])

        entry.post(user=user)
        return entry


def post_supplier_bill_payment_to_gl(
    bill,
    amount: Decimal,
    *,
    payment_date=None,
    payment_mode: str = "Bank Transfer",
    reference_number: str = "",
    bank_account=None,
    notes: str = "",
    user=None,
) -> JournalEntry:
    """
    Posts a General Ledger JournalEntry when settling a Posted PurchaseBill:
    Debit: Sundry Creditors (2110) [amount]
    Credit: Cash in Hand (1110) / selected BankAccount GL / Bank Accounts (1120) [amount]
    """
    pay_amt = Decimal(str(amount)).quantize(Decimal("0.01"))
    if pay_amt <= Decimal("0.00"):
        raise ValueError("Supplier payment amount must be positive.")

    with transaction.atomic():
        t_date = payment_date or timezone.localdate()
        branch = bill.branch
        fy, period = get_or_create_financial_period(t_date, branch)

        creditors_acct = get_or_create_gl_account("2110", "Sundry Creditors", "Liabilities")
        if payment_mode == "Cash":
            asset_acct = get_or_create_gl_account("1110", "Cash in Hand", "Assets")
        elif bank_account is not None and getattr(bank_account, "gl_account", None) is not None:
            asset_acct = bank_account.gl_account
        else:
            asset_acct = get_or_create_gl_account("1120", "Bank Accounts", "Assets")

        entry_number = FinanceSequence.next_code("PAY")
        ref_label = f" ref:{reference_number}" if reference_number else ""
        entry = JournalEntry.objects.create(
            entry_number=entry_number,
            entry_type="Payment",
            date=t_date,
            fiscal_year=fy,
            accounting_period=period,
            status="Draft",
            narration=(
                f"Supplier payment ({payment_mode}{ref_label}) to {bill.supplier.name} "
                f"against bill {bill.code}"
            ),
            source_document_type="PurchaseBillPayment",
            source_document_id=bill.id,
            idempotency_key=f"PURCHASE-PAY-{bill.id}-{entry_number}",
            branch=branch,
            created_by=user if getattr(user, "is_authenticated", False) else None,
        )

        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=creditors_acct,
            debit_amount=pay_amt,
            credit_amount=Decimal("0.00"),
            description=f"Vendor payable settlement for bill {bill.code}{ref_label}",
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=asset_acct,
            debit_amount=Decimal("0.00"),
            credit_amount=pay_amt,
            description=f"Paid via {payment_mode}{ref_label} ({notes})" if notes else f"Paid via {payment_mode}{ref_label}",
        )

        entry.post(user=user)
        return entry


def get_system_financial_reconciliation():
    """
    Executes a comprehensive, read-only system financial and sub-ledger reconciliation:
    1. General Ledger Trial Balance: Verifies sum(Debit) == sum(Credit) across all posted journal entries.
    2. Inventory Stock Ledger: Verifies sum(WarehouseStock.quantity) == net(StockMovement direction='IN' - 'OUT').
    3. Accounts Receivable: Reconciles posted unpaid sales invoice balances against Debtor (1120) account balance.
    4. Accounts Payable: Reconciles posted unpaid purchase bill balances against Creditor (2110) account balance.
    5. Tax Balances: Aggregates posted Input GST and Output GST ledgers.
    """
    from django.db.models import DecimalField, F, Sum, Value
    from django.db.models.functions import Coalesce
    from apps.catalog.models import StockMovement, WarehouseStock
    from apps.purchases.models import PurchaseBill
    from apps.sales.models import SalesInvoice

    # 1. GL Balance check
    gl_totals = JournalEntryLine.objects.filter(journal_entry__status="Posted").aggregate(
        total_debit=Coalesce(Sum("debit_amount"), Value(Decimal("0.00")), output_field=DecimalField()),
        total_credit=Coalesce(Sum("credit_amount"), Value(Decimal("0.00")), output_field=DecimalField()),
    )
    total_debit = gl_totals["total_debit"]
    total_credit = gl_totals["total_credit"]
    gl_variance = total_debit - total_credit
    posted_entries_count = JournalEntry.objects.filter(status="Posted").count()

    # 2. Inventory check
    total_stock_qty = WarehouseStock.objects.aggregate(
        total=Coalesce(Sum("quantity"), Value(Decimal("0.00")), output_field=DecimalField())
    )["total"]

    movements_in = StockMovement.objects.filter(direction="IN").aggregate(
        total=Coalesce(Sum("quantity"), Value(Decimal("0.00")), output_field=DecimalField())
    )["total"]

    movements_out = StockMovement.objects.filter(direction="OUT").aggregate(
        total=Coalesce(Sum("quantity"), Value(Decimal("0.00")), output_field=DecimalField())
    )["total"]

    net_movement_qty = movements_in - movements_out
    stock_variance = total_stock_qty - net_movement_qty

    # 3. Accounts Receivable (AR) check
    ar_invoice_unpaid = SalesInvoice.objects.filter(status__in=["Pending", "Partial"]).aggregate(
        total=Coalesce(Sum(F("total_amount") - F("received_amount")), Value(Decimal("0.00")), output_field=DecimalField())
    )["total"]

    def _get_account_balance(acct_code):
        acct = Account.objects.filter(code=acct_code).first()
        if not acct:
            return Decimal("0.00")
        line_sums = JournalEntryLine.objects.filter(journal_entry__status="Posted", account=acct).aggregate(
            deb=Coalesce(Sum("debit_amount"), Value(Decimal("0.00")), output_field=DecimalField()),
            crd=Coalesce(Sum("credit_amount"), Value(Decimal("0.00")), output_field=DecimalField()),
        )
        if acct.normal_balance == "Debit":
            return acct.opening_balance + line_sums["deb"] - line_sums["crd"]
        else:
            return acct.opening_balance + line_sums["crd"] - line_sums["deb"]

    debtor_gl_balance = _get_account_balance("1120")

    # 4. Accounts Payable (AP) check
    ap_bill_unpaid = PurchaseBill.objects.filter(stage="Posted", payment_status__in=["Pending", "Partial", "Partially Paid"]).aggregate(
        total=Coalesce(Sum("balance_amount"), Value(Decimal("0.00")), output_field=DecimalField())
    )["total"]

    creditor_gl_balance = _get_account_balance("2110")

    # 5. GST Ledger balances
    input_gst_balance = _get_account_balance("1150")
    output_gst_balance = _get_account_balance("2150")

    is_reconciled = (gl_variance == Decimal("0.00"))

    return {
        "is_reconciled": is_reconciled,
        "as_of": timezone.now().isoformat(),
        "general_ledger": {
            "posted_entries": posted_entries_count,
            "total_debit": str(total_debit),
            "total_credit": str(total_credit),
            "variance": str(gl_variance),
            "balanced": (gl_variance == Decimal("0.00")),
        },
        "inventory": {
            "warehouse_stock_quantity": str(total_stock_qty),
            "net_movement_quantity": str(net_movement_qty),
            "inward_movements": str(movements_in),
            "outward_movements": str(movements_out),
            "variance": str(stock_variance),
            "balanced": (stock_variance == Decimal("0.00")),
        },
        "accounts_receivable": {
            "unpaid_invoices_balance": str(ar_invoice_unpaid),
            "debtor_gl_balance": str(debtor_gl_balance),
        },
        "accounts_payable": {
            "unpaid_bills_balance": str(ap_bill_unpaid),
            "creditor_gl_balance": str(creditor_gl_balance),
        },
        "gst_summary": {
            "input_gst_ledger": str(input_gst_balance),
            "output_gst_ledger": str(output_gst_balance),
            "net_gst_liability": str(output_gst_balance - input_gst_balance),
        },
    }


def post_payroll_run_to_gl(
    payroll_run,
    *,
    payment_account: Account | None = None,
    user=None,
) -> JournalEntry | None:
    """
    Creates and posts an idempotent General Ledger JournalEntry when a PayrollRun
    transitions to 'Processed':
      Debit:  Salaries & Wages (5210)         [gross_amount]
      Credit: Selected Bank/Cash Account      [net_amount]
      Credit: Statutory & Tax Payables (2140) [deductions_amount] (if > 0)
    Returns the posted JournalEntry or None when gross_amount <= 0.
    """
    gross_amt = Decimal(str(payroll_run.gross_amount or "0.00")).quantize(Decimal("0.01"))
    net_amt = Decimal(str(payroll_run.net_amount or "0.00")).quantize(Decimal("0.01"))
    ded_amt = Decimal(str(payroll_run.deductions_amount or "0.00")).quantize(Decimal("0.01"))

    if gross_amt <= Decimal("0.00"):
        return None

    idem_key = f"PAYROLL-RUN-{payroll_run.id}"
    with transaction.atomic():
        existing = JournalEntry.objects.filter(idempotency_key=idem_key).first()
        if existing:
            return existing

        t_date = payroll_run.processed_date or timezone.localdate()
        fy, period = get_or_create_financial_period(t_date, None)

        salary_exp_acct = get_or_create_gl_account("5210", "Salaries & Wages", "Expenses")
        reimb_exp_acct = get_or_create_gl_account("5310", "Staff & Office Expense Reimbursements", "Expenses")
        statutory_acct = get_or_create_gl_account("2140", "Statutory & Tax Payables", "Liabilities")
        credit_asset_acct = payment_account or get_or_create_gl_account("1120", "Bank Accounts", "Assets")

        reimb_total = Decimal(
            str(payroll_run.slips.aggregate(total=Sum("reimbursement"))["total"] or "0.00")
        ).quantize(Decimal("0.01"))
        reimb_total = min(gross_amt, max(Decimal("0.00"), reimb_total))
        salary_part = (gross_amt - reimb_total).quantize(Decimal("0.01"))

        # Keep exact double-entry balance if clamping/rounding creates minor variance
        credit_total = net_amt + ded_amt
        diff = gross_amt - credit_total
        if diff != Decimal("0.00"):
            net_amt = max(Decimal("0.00"), (gross_amt - ded_amt).quantize(Decimal("0.01")))
            if gross_amt != net_amt + ded_amt:
                ded_amt = max(Decimal("0.00"), (gross_amt - net_amt).quantize(Decimal("0.01")))

        entry_number = FinanceSequence.next_code("PAY")
        entry = JournalEntry.objects.create(
            entry_number=entry_number,
            entry_type="Payment",
            date=t_date,
            fiscal_year=fy,
            accounting_period=period,
            status="Draft",
            narration=(
                f"Payroll disbursement for {payroll_run.month} ({payroll_run.code}) "
                f"paid from {credit_asset_acct.code} {credit_asset_acct.name}"
            ),
            source_document_type="PayrollRun",
            source_document_id=payroll_run.id,
            idempotency_key=idem_key,
            created_by=user if getattr(user, "is_authenticated", False) else None,
        )

        line_no = 1
        if salary_part > Decimal("0.00"):
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_no,
                account=salary_exp_acct,
                debit_amount=salary_part,
                credit_amount=Decimal("0.00"),
                description=f"Gross salaries for {payroll_run.month} ({payroll_run.total_employees} staff)",
            )
            line_no += 1
        if reimb_total > Decimal("0.00"):
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_no,
                account=reimb_exp_acct,
                debit_amount=reimb_total,
                credit_amount=Decimal("0.00"),
                description=f"Staff company expense bill reimbursements ({payroll_run.month})",
            )
            line_no += 1
        if net_amt > Decimal("0.00"):
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_no,
                account=credit_asset_acct,
                debit_amount=Decimal("0.00"),
                credit_amount=net_amt,
                description=f"Net salary & reimbursement payout via {credit_asset_acct.name}",
            )
            line_no += 1
        if ded_amt > Decimal("0.00"):
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_no,
                account=statutory_acct,
                debit_amount=Decimal("0.00"),
                credit_amount=ded_amt,
                description=f"PF / ESI / PT / TDS statutory deductions ({payroll_run.month})",
            )

        entry.post(user=user)
        return entry


def post_expense_claim_to_gl(
    claim,
    *,
    payment_account: Account | None = None,
    user=None,
) -> JournalEntry | None:
    """
    Posts an idempotent Payment JournalEntry when an Approved ExpenseClaim is settled
    directly from Cash or Bank outside of Monthly Payroll:
      Debit:  Staff & Office Expense Reimbursements (5310)  [amount]
      Credit: Selected Cash / Bank GL Account                [amount]
    """
    amt = Decimal(str(claim.amount or "0.00")).quantize(Decimal("0.01"))
    if amt <= Decimal("0.00"):
        return None

    idem_key = f"EXPENSE-CLAIM-{claim.id}"
    with transaction.atomic():
        existing = JournalEntry.objects.filter(idempotency_key=idem_key).first()
        if existing:
            return existing

        t_date = timezone.localdate()
        fy, period = get_or_create_financial_period(t_date, None)

        exp_acct = get_or_create_gl_account("5310", "Staff & Office Expense Reimbursements", "Expenses")
        credit_asset_acct = payment_account or get_or_create_gl_account("1110", "Cash in Hand", "Assets")

        entry_number = FinanceSequence.next_code("PAY")
        emp_name = claim.employee.name if getattr(claim, "employee", None) else "Staff"
        entry = JournalEntry.objects.create(
            entry_number=entry_number,
            entry_type="Payment",
            date=t_date,
            fiscal_year=fy,
            accounting_period=period,
            status="Draft",
            narration=f"Expense claim {claim.code} ({claim.category}: {claim.title}) reimbursed to {emp_name} via {credit_asset_acct.name}",
            source_document_type="ExpenseClaim",
            source_document_id=claim.id,
            idempotency_key=idem_key,
            created_by=user if getattr(user, "is_authenticated", False) else None,
        )

        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=exp_acct,
            debit_amount=amt,
            credit_amount=Decimal("0.00"),
            description=f"{claim.code} — {claim.title}",
        )
        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=2,
            account=credit_asset_acct,
            debit_amount=Decimal("0.00"),
            credit_amount=amt,
            description=f"Direct reimbursement to {emp_name} from {credit_asset_acct.name}",
        )
        entry.post(user=user)
        return entry


def post_sales_return_to_gl(sales_return, user=None) -> JournalEntry | None:
    """
    Posts an idempotent Credit Note JournalEntry for an Approved SalesReturn:
      Debit:  Sales (4100 / 4110)          [taxable amount]
      Debit:  GST Output Payable (2120)    [tax amount] (if > 0)
      Credit: Sundry Debtors (1130)        [total_amount]
    Guaranteed idempotent via idempotency_key = f"SALES-RET-{sales_return.id}".
    """
    total_amt = Decimal(str(sales_return.total_amount or "0.00")).quantize(Decimal("0.01"))
    if sales_return.status != "Approved" or total_amt <= Decimal("0.00"):
        return None
    if getattr(sales_return.invoice, "is_non_gst", False):
        return None

    idem_key = f"SALES-RET-{sales_return.id}"
    existing = JournalEntry.objects.filter(idempotency_key=idem_key).first()
    if existing:
        return existing

    with transaction.atomic():
        t_date = sales_return.return_date or timezone.localdate()
        invoice = sales_return.invoice
        branch = getattr(invoice, "branch", None)
        fy, period = get_or_create_financial_period(t_date, branch)

        debtors_acct = get_or_create_gl_account("1130", "Sundry Debtors", "Assets")
        is_interstate = (getattr(invoice, "igst_amount", Decimal("0.00")) or Decimal("0.00")) > Decimal("0.00")
        sales_acct = get_or_create_gl_account(
            "4110" if is_interstate else "4100",
            "Sales — Interstate" if is_interstate else "Sales — Kerala",
            "Income",
        )
        gst_acct = get_or_create_gl_account("2120", "GST Output Payable", "Liabilities")

        tax_total = sum(
            (Decimal(str(ln.tax_amount or "0.00")) for ln in sales_return.lines.all()),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"))
        tax_total = min(tax_total, total_amt)
        taxable_total = (total_amt - tax_total).quantize(Decimal("0.01"))

        entry_number = FinanceSequence.next_code("CN")
        entry = JournalEntry.objects.create(
            entry_number=entry_number,
            entry_type="Credit Note",
            date=t_date,
            fiscal_year=fy,
            accounting_period=period,
            status="Draft",
            narration=f"Sales Return {sales_return.code} against {invoice.code} ({invoice.customer.name})",
            source_document_type="SalesReturn",
            source_document_id=sales_return.id,
            idempotency_key=idem_key,
            branch=branch,
            created_by=user if getattr(user, "is_authenticated", False) else None,
        )

        line_no = 1
        if taxable_total > Decimal("0.00"):
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_no,
                account=sales_acct,
                debit_amount=taxable_total,
                credit_amount=Decimal("0.00"),
                description=f"Sales reversal for return {sales_return.code}",
            )
            line_no += 1
        if tax_total > Decimal("0.00"):
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_no,
                account=gst_acct,
                debit_amount=tax_total,
                credit_amount=Decimal("0.00"),
                description=f"Output GST reversal for return {sales_return.code}",
            )
            line_no += 1

        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=line_no,
            account=debtors_acct,
            debit_amount=Decimal("0.00"),
            credit_amount=total_amt,
            description=f"Customer receivable credit for {sales_return.code}",
        )

        entry.post(user=user)
        return entry


def post_credit_note_to_gl(credit_note, user=None) -> JournalEntry | None:
    """
    Posts an idempotent GL JournalEntry for an Adjusted/Refunded standalone CreditNote.
    If linked to an already-posted SalesReturn, reuses SALES-RET-{id} to prevent double posting.
      Debit:  Sales (4100 / 4110)          [taxable portion]
      Debit:  GST Output Payable (2120)    [proportional GST if linked GST invoice]
      Credit: Sundry Debtors (1130) [Adjusted] or Bank Accounts (1120) [Refunded]
    """
    if credit_note.sales_return_id:
        ret_entry = JournalEntry.objects.filter(
            idempotency_key=f"SALES-RET-{credit_note.sales_return_id}"
        ).first()
        if ret_entry:
            return ret_entry

    total_amt = Decimal(str(credit_note.amount or "0.00")).quantize(Decimal("0.01"))
    if credit_note.status not in ("Adjusted", "Refunded") or total_amt <= Decimal("0.00"):
        return None
    if credit_note.invoice and getattr(credit_note.invoice, "is_non_gst", False):
        return None

    idem_key = f"CREDIT-NOTE-{credit_note.id}"
    existing = JournalEntry.objects.filter(idempotency_key=idem_key).first()
    if existing:
        return existing

    with transaction.atomic():
        t_date = credit_note.note_date or timezone.localdate()
        invoice = credit_note.invoice
        branch = getattr(invoice, "branch", None) if invoice else None
        fy, period = get_or_create_financial_period(t_date, branch)

        is_interstate = (
            getattr(invoice, "igst_amount", Decimal("0.00")) or Decimal("0.00")
        ) > Decimal("0.00") if invoice else False
        sales_acct = get_or_create_gl_account(
            "4110" if is_interstate else "4100",
            "Sales — Interstate" if is_interstate else "Sales — Kerala",
            "Income",
        )
        gst_acct = get_or_create_gl_account("2120", "GST Output Payable", "Liabilities")
        credit_acct = (
            get_or_create_gl_account("1120", "Bank Accounts", "Assets")
            if credit_note.status == "Refunded"
            else get_or_create_gl_account("1130", "Sundry Debtors", "Assets")
        )

        tax_part = Decimal("0.00")
        if invoice and (invoice.total_amount or Decimal("0.00")) > Decimal("0.00") and (invoice.tax_amount or Decimal("0.00")) > Decimal("0.00"):
            tax_part = (total_amt * invoice.tax_amount / invoice.total_amount).quantize(Decimal("0.01"))
            tax_part = min(tax_part, total_amt)
        taxable_part = (total_amt - tax_part).quantize(Decimal("0.01"))

        entry_number = FinanceSequence.next_code("CN")
        entry = JournalEntry.objects.create(
            entry_number=entry_number,
            entry_type="Credit Note",
            date=t_date,
            fiscal_year=fy,
            accounting_period=period,
            status="Draft",
            narration=f"Credit Note {credit_note.code} for {credit_note.customer.name}"
            + (f" against {invoice.code}" if invoice else ""),
            source_document_type="CreditNote",
            source_document_id=credit_note.id,
            idempotency_key=idem_key,
            branch=branch,
            created_by=user if getattr(user, "is_authenticated", False) else None,
        )

        line_no = 1
        if taxable_part > Decimal("0.00"):
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_no,
                account=sales_acct,
                debit_amount=taxable_part,
                credit_amount=Decimal("0.00"),
                description=f"Credit note revenue adjustment ({credit_note.code})",
            )
            line_no += 1
        if tax_part > Decimal("0.00"):
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_no,
                account=gst_acct,
                debit_amount=tax_part,
                credit_amount=Decimal("0.00"),
                description=f"Output GST adjustment ({credit_note.code})",
            )
            line_no += 1

        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=line_no,
            account=credit_acct,
            debit_amount=Decimal("0.00"),
            credit_amount=total_amt,
            description=f"{'Refund payout' if credit_note.status == 'Refunded' else 'Receivable credit'} ({credit_note.code})",
        )

        entry.post(user=user)
        return entry


def post_purchase_return_to_gl(purchase_return, user=None) -> JournalEntry | None:
    """
    Posts an idempotent Debit Note JournalEntry for an Approved/Debit-Note-Issued PurchaseReturn:
      Debit:  Sundry Creditors (2110)      [total_amount]
      Credit: Purchases (5100)             [taxable amount]
      Credit: GST Input Tax (1150)         [tax amount] (if > 0)
    Guaranteed idempotent via idempotency_key = f"PUR-RET-{purchase_return.id}".
    """
    total_amt = Decimal(str(purchase_return.total_amount or "0.00")).quantize(Decimal("0.01"))
    if purchase_return.status not in ("Approved", "Debit note issued") or total_amt <= Decimal("0.00"):
        return None
    if purchase_return.bill.stage != "Posted":
        return None

    idem_key = f"PUR-RET-{purchase_return.id}"
    existing = JournalEntry.objects.filter(idempotency_key=idem_key).first()
    if existing:
        return existing

    with transaction.atomic():
        t_date = purchase_return.return_date or timezone.localdate()
        bill = purchase_return.bill
        branch = getattr(bill, "branch", None)
        fy, period = get_or_create_financial_period(t_date, branch)

        creditors_acct = get_or_create_gl_account("2110", "Sundry Creditors", "Liabilities")
        purchase_acct = get_or_create_gl_account("5100", "Purchases", "Expense")
        gst_acct = get_or_create_gl_account("1150", "GST Input Tax", "Assets")

        tax_total = sum(
            (Decimal(str(ln.tax_amount or "0.00")) for ln in purchase_return.lines.all()),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"))
        tax_total = min(tax_total, total_amt) if gst_registered() else Decimal("0.00")
        taxable_total = (total_amt - tax_total).quantize(Decimal("0.01"))

        entry_number = FinanceSequence.next_code("DN")
        entry = JournalEntry.objects.create(
            entry_number=entry_number,
            entry_type="Debit Note",
            date=t_date,
            fiscal_year=fy,
            accounting_period=period,
            status="Draft",
            narration=f"Purchase Return {purchase_return.code} against {bill.code} ({bill.supplier.name})",
            source_document_type="PurchaseReturn",
            source_document_id=purchase_return.id,
            idempotency_key=idem_key,
            branch=branch,
            created_by=user if getattr(user, "is_authenticated", False) else None,
        )

        JournalEntryLine.objects.create(
            journal_entry=entry,
            line_number=1,
            account=creditors_acct,
            debit_amount=total_amt,
            credit_amount=Decimal("0.00"),
            description=f"Vendor payable debit note for {purchase_return.code}",
        )
        line_no = 2
        if taxable_total > Decimal("0.00"):
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_no,
                account=purchase_acct,
                debit_amount=Decimal("0.00"),
                credit_amount=taxable_total,
                description=f"Purchase return credit ({purchase_return.code})",
            )
            line_no += 1
        if tax_total > Decimal("0.00"):
            JournalEntryLine.objects.create(
                journal_entry=entry,
                line_number=line_no,
                account=gst_acct,
                debit_amount=Decimal("0.00"),
                credit_amount=tax_total,
                description=f"Input GST reversal ({purchase_return.code})",
            )

        entry.post(user=user)
        return entry



