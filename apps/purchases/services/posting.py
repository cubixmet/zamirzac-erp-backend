"""
Purchase Bill Posting Service.
Coordinates:
- Purchase bill validation.
- Inventory stock receipt movement and warehouse stock balance updates.
- General Ledger journal entry posting and tax accounting.
- Idempotency protection and failure rollback.
- Audit logging.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.catalog.models import StockMovement, WarehouseStock
from apps.catalog.services import record_stock_movement
from apps.core.models import AuditLog, Branch
from apps.finance.models import JournalEntry
from apps.finance.services import post_purchase_bill_to_gl, post_purchase_return_to_gl
from apps.purchases.models import PurchaseBill, PurchaseReturn

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser


def post_purchase_bill(
    bill: PurchaseBill,
    user: AbstractBaseUser | None = None,
) -> tuple[PurchaseBill, JournalEntry | None]:
    """
    Atomically posts a Purchase Bill to Inventory and General Ledger.
    Uses select_for_update to serialize concurrent posting requests and guarantee idempotency.
    """
    with transaction.atomic():
        # Lock bill row
        bill_id = bill.id if hasattr(bill, "id") else bill
        locked_bill = (
            PurchaseBill.objects.select_for_update(of=("self",))
            .select_related("supplier", "branch")
            .prefetch_related("lines__item")
            .get(id=bill_id)
        )

        # Block posting voided/cancelled bills
        if locked_bill.stage == "Cancelled":
            raise ValidationError(
                f"Cannot post cancelled purchase bill {locked_bill.code}."
            )

        # Idempotency check: if already posted, return existing record and GL entry
        if locked_bill.stage == "Posted":
            gl_entry = JournalEntry.objects.filter(
                idempotency_key=f"PURCHASE-BILL-{locked_bill.id}"
            ).first()
            return locked_bill, gl_entry

        # Validation: line items
        lines = list(locked_bill.lines.all())
        if not lines:
            raise ValidationError(
                f"Cannot post purchase bill {locked_bill.code}: no line items found."
            )

        # Validation: amounts
        if locked_bill.total_amount <= Decimal("0.00"):
            raise ValidationError(
                f"Cannot post purchase bill {locked_bill.code}: total amount must be positive."
            )

        # Validation: branch / warehouse resolution in strict priority order:
        # 1) Explicit branch on bill
        # 2) Acting user's branch (or linked employee branch if present)
        # 3) Sole active branch (ambiguous multi-branch fallback returns 400)
        branch = locked_bill.branch
        if not branch and user is not None:
            user_branch = getattr(user, "branch", None)
            if user_branch and getattr(user_branch, "is_active", False):
                branch = user_branch
            else:
                try:
                    from apps.hr.views import get_user_employee
                    emp = get_user_employee(user)
                    emp_branch = getattr(emp, "branch", None) if emp else None
                    if emp_branch and getattr(emp_branch, "is_active", False):
                        branch = emp_branch
                except Exception:
                    pass
            if branch:
                locked_bill.branch = branch
                locked_bill.save(update_fields=["branch", "updated_at"])

        if not branch:
            active_branches = list(Branch.objects.filter(is_active=True).order_by("id")[:2])
            if len(active_branches) == 1:
                branch = active_branches[0]
                locked_bill.branch = branch
                locked_bill.save(update_fields=["branch", "updated_at"])
            elif len(active_branches) > 1:
                raise ValidationError(
                    f"Cannot post purchase bill {locked_bill.code}: multiple active branches exist; please select a branch/warehouse on the bill."
                )
            else:
                raise ValidationError(
                    f"Cannot post purchase bill {locked_bill.code}: no active branch/warehouse configured."
                )

        # 1. Update Inventory and record Stock Movements
        for line in lines:
            item = line.item
            if item.item_type != "Service":
                existing_movement = StockMovement.objects.filter(
                    reference_document=locked_bill.code,
                    item=item,
                    branch=branch,
                    movement_type="Purchase Receipt",
                ).first()

                if not existing_movement:
                    StockMovement.objects.create(
                        item=item,
                        branch=branch,
                        movement_type="Purchase Receipt",
                        direction="IN",
                        quantity=line.quantity,
                        unit_cost=line.unit_price,
                        reference_document=locked_bill.code,
                        notes=f"Goods received from Purchase Bill {locked_bill.code} ({locked_bill.supplier.name})",
                        created_by=user if getattr(user, "is_authenticated", False) else None,
                    )

                    wh_stock, _ = WarehouseStock.objects.select_for_update().get_or_create(
                        item=item,
                        branch=branch,
                        defaults={"quantity": Decimal("0.0000")},
                    )
                    wh_stock.quantity += line.quantity
                    wh_stock.last_movement_at = timezone.now()
                    wh_stock.save(update_fields=["quantity", "last_movement_at", "updated_at"])

        # 2. Post to General Ledger
        gl_entry = post_purchase_bill_to_gl(locked_bill, user=user)

        # 3. Transition bill stage to Posted
        locked_bill.stage = "Posted"
        locked_bill.save(update_fields=["stage", "updated_at"])

        # 4. Audit Log
        actor = user if getattr(user, "is_authenticated", False) else None
        AuditLog.objects.create(
            user=actor,
            user_name=getattr(actor, "name", "System") if actor else "System",
            action="Posted",
            module="Purchase",
            record=locked_bill.code,
            description=f"Posted Purchase Bill {locked_bill.code} to Inventory and General Ledger (GL: {gl_entry.entry_number if gl_entry else 'N/A'})",
        )

        return locked_bill, gl_entry


def approve_purchase_return(
    purchase_return: PurchaseReturn,
    user: AbstractBaseUser | None = None,
) -> tuple[PurchaseReturn, JournalEntry | None]:
    """
    Atomically approves a Pending PurchaseReturn and issues its Debit Note:
      1. Validates original PurchaseBill is Posted (so stock & GL exist).
      2. Dispatches StockMovement ('Purchase Return', OUT) from WarehouseStock (non-negative).
      3. Posts balanced Debit Note GL JournalEntry (Dr Creditors / Cr Purchases + GST Input).
      4. Transitions PurchaseReturn to 'Debit note issued' and syncs bill balance.
    """
    with transaction.atomic():
        locked_pr = (
            PurchaseReturn.objects.select_for_update(of=("self",))
            .select_related("bill", "bill__supplier", "bill__branch")
            .prefetch_related("lines__item")
            .get(pk=purchase_return.pk)
        )
        if locked_pr.status == "Rejected":
            raise ValidationError(
                f"Rejected purchase return {locked_pr.code} cannot be approved."
            )

        if locked_pr.status in ("Approved", "Debit note issued"):
            gl_entry = post_purchase_return_to_gl(locked_pr, user=user)
            return locked_pr, gl_entry

        locked_bill = PurchaseBill.objects.select_for_update().get(pk=locked_pr.bill_id)
        if locked_bill.stage != "Posted":
            raise ValidationError(
                f"Purchase bill {locked_bill.code} must be Posted to Inventory & GL before approving purchase return {locked_pr.code}."
            )

        lines = list(locked_pr.lines.all())
        if not lines:
            raise ValidationError(f"Purchase return {locked_pr.code} has no line items.")

        branch = locked_bill.branch
        if not branch and user is not None:
            user_branch = getattr(user, "branch", None)
            if user_branch and getattr(user_branch, "is_active", False):
                branch = user_branch
        if not branch:
            branch = Branch.objects.filter(is_active=True).order_by("id").first()
        if not branch:
            raise ValidationError(
                f"Cannot approve purchase return {locked_pr.code}: no active branch/warehouse configured."
            )

        actor = user if getattr(user, "is_authenticated", False) else None
        for ln in lines:
            if ln.item and ln.item.item_type != "Service":
                record_stock_movement(
                    item=ln.item,
                    branch=branch,
                    movement_type="Purchase Return",
                    direction="OUT",
                    quantity=ln.quantity,
                    unit_cost=ln.unit_price,
                    reference_document=locked_pr.code,
                    notes=f"Purchase Return {locked_pr.code} against {locked_bill.code}",
                    user=actor,
                    check_duplicate=True,
                    allow_negative=False,
                )

        locked_pr.status = "Debit note issued"
        locked_pr.save(update_fields=["status", "updated_at"])

        gl_entry = post_purchase_return_to_gl(locked_pr, user=user)

        locked_bill.recalculate_totals()
        locked_bill.save(update_fields=["balance_amount", "payment_status", "updated_at"])

        AuditLog.objects.create(
            user=actor,
            user_name=getattr(actor, "name", "System") if actor else "System",
            action="ApprovePurchaseReturn",
            module="Purchase",
            record=locked_pr.code,
            description=(
                f"Approved purchase return {locked_pr.code} against {locked_bill.code}"
                + (f" (Debit Note GL: {gl_entry.entry_number})" if gl_entry else "")
            ),
        )

        return locked_pr, gl_entry
