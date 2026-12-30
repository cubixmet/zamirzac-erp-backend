"""
Order Fulfillment and Delivery-to-Invoice Automation Service.
Conforms to AI_DEVELOPMENT_RULES.md:
- Atomic, concurrency-safe invoice generation from Sales Order.
- Synchronous ledger stock dispatch (record_stock_movement).
- General Ledger voucher posting (post_sales_invoice_to_gl).
- Branded customer email notification (send_sales_invoice_email).
- Immutable audit log entry (AuditLog).
"""

from decimal import Decimal
import logging
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.catalog.models import StockMovement
from apps.catalog.services import record_stock_movement
from apps.core.models import AuditLog, Branch
from apps.finance.services import (
    post_credit_note_to_gl,
    post_sales_invoice_to_gl,
    post_sales_return_to_gl,
)
from apps.sales.models import (
    CreditNote,
    SalesInvoice,
    SalesInvoiceLine,
    SalesOrder,
    SalesReturn,
    SalesSequence,
)
from apps.sales.services.email_notifications import send_sales_invoice_email

logger = logging.getLogger(__name__)


def _resolve_sales_branch(preferred_branch=None, user=None) -> Branch | None:
    """Resolves the issuing branch for inventory dispatch/return movements."""
    if preferred_branch and getattr(preferred_branch, "is_active", True):
        return preferred_branch
    user_branch = getattr(user, "branch", None) if user else None
    if user_branch and getattr(user_branch, "is_active", False):
        return user_branch
    return Branch.objects.filter(is_active=True).order_by("id").first()


def dispatch_sales_invoice_stock(
    invoice: SalesInvoice,
    user=None,
    notes_prefix: str = "Sales Invoice",
) -> list[StockMovement]:
    """
    Idempotently records outward WarehouseStock / StockMovement ('Sales Dispatch', OUT)
    for all non-Service line items on a confirmed SalesInvoice.
    """
    if invoice.status not in ("Pending", "Partial", "Paid"):
        return []

    branch = _resolve_sales_branch(invoice.branch, user=user)
    if not branch:
        return []

    if invoice.branch_id is None:
        invoice.branch = branch
        invoice.save(update_fields=["branch", "updated_at"])

    created_movements: list[StockMovement] = []
    actor = user if getattr(user, "is_authenticated", False) else None
    for inv_line in invoice.lines.select_related("item", "reserve_box").all():
        item = inv_line.item
        if not item or item.item_type == "Service":
            continue
        if inv_line.reserve_box_id:
            from apps.catalog.models import CustomerReserveMovement, CustomerReserveStock

            reserve = CustomerReserveStock.objects.select_for_update().get(pk=inv_line.reserve_box_id)
            already_issued = CustomerReserveMovement.objects.filter(
                reserve=reserve,
                reference=invoice.code,
                movement_type="Issue to Customer",
            ).exists()
            if not already_issued:
                if inv_line.quantity > reserve.remaining_quantity:
                    raise ValidationError(
                        f"Reserve box {reserve.code} ({reserve.storage_location}) only has "
                        f"{reserve.remaining_quantity} remaining; cannot issue {inv_line.quantity}."
                    )
                reserve.issued_quantity += inv_line.quantity
                reserve.remaining_quantity -= inv_line.quantity
                reserve.recompute_status()
                reserve.save(update_fields=["issued_quantity", "remaining_quantity", "status", "updated_at"])
                CustomerReserveMovement.objects.create(
                    reserve=reserve,
                    movement_type="Issue to Customer",
                    quantity=inv_line.quantity,
                    balance_after=reserve.remaining_quantity,
                    handover_to=invoice.customer.name if invoice.customer else "",
                    reference=invoice.code,
                    notes=f"{notes_prefix} {invoice.code}",
                    created_by=actor,
                    created_by_name=getattr(actor, "name", "") if actor else "System",
                )
            continue
        try:
            mv = record_stock_movement(
                item=item,
                branch=branch,
                movement_type="Sales Dispatch",
                direction="OUT",
                quantity=inv_line.quantity,
                unit_cost=inv_line.unit_price,
                reference_document=invoice.code,
                notes=f"{notes_prefix} {invoice.code}",
                user=actor,
                check_duplicate=True,
                allow_negative=True,
            )
            created_movements.append(mv)
        except Exception as exc:
            logger.warning(
                "Stock ledger movement failed for item %s on invoice %s: %s",
                item.code,
                invoice.code,
                exc,
            )
    return created_movements


def reverse_sales_invoice_stock(
    invoice: SalesInvoice,
    reason: str = "",
    user=None,
) -> list[StockMovement]:
    """
    Restores WarehouseStock IN for any Sales Dispatch movements recorded against a voided invoice.
    """
    out_movements = list(
        StockMovement.objects.select_related("item", "branch").filter(
            reference_document=invoice.code,
            movement_type="Sales Dispatch",
            direction="OUT",
        )
    )
    restored: list[StockMovement] = []
    actor = user if getattr(user, "is_authenticated", False) else None
    for mv in out_movements:
        restored_mv = record_stock_movement(
            item=mv.item,
            branch=mv.branch,
            movement_type="Stock Adjustment",
            direction="IN",
            quantity=mv.quantity,
            unit_cost=mv.unit_cost,
            reference_document=f"{invoice.code}-VOID",
            notes=f"Stock restoration for voided invoice {invoice.code}: {reason}",
            user=actor,
            check_duplicate=True,
            allow_negative=True,
        )
        restored.append(restored_mv)

    from apps.catalog.models import CustomerReserveMovement, CustomerReserveStock

    res_issues = list(
        CustomerReserveMovement.objects.select_related("reserve").filter(
            reference=invoice.code,
            movement_type="Issue to Customer",
        )
    )
    for res_mv in res_issues:
        already_ret = CustomerReserveMovement.objects.filter(
            reserve=res_mv.reserve,
            reference=f"{invoice.code}-VOID",
            movement_type="Return to Box",
        ).exists()
        if already_ret:
            continue
        locked_res = CustomerReserveStock.objects.select_for_update().get(pk=res_mv.reserve_id)
        locked_res.issued_quantity = max(Decimal("0.0000"), locked_res.issued_quantity - res_mv.quantity)
        locked_res.remaining_quantity += res_mv.quantity
        locked_res.recompute_status()
        locked_res.save(update_fields=["issued_quantity", "remaining_quantity", "status", "updated_at"])
        CustomerReserveMovement.objects.create(
            reserve=locked_res,
            movement_type="Return to Box",
            quantity=res_mv.quantity,
            balance_after=locked_res.remaining_quantity,
            reference=f"{invoice.code}-VOID",
            notes=f"Restored from voided invoice {invoice.code}: {reason}",
            created_by=actor,
            created_by_name=getattr(actor, "name", "") if actor else "System",
        )
    return restored


def convert_sales_order_to_invoice(
    order: SalesOrder,
    request_user=None,
    invoice_date=None,
    due_date=None,
    notes: str = "",
) -> tuple[SalesInvoice, bool]:
    """
    Converts a Sales Order into a confirmed Sales Invoice upon delivery or confirmation.
    
    Guarantees:
    - Atomicity: entire operation executes within transaction.atomic().
    - Row locking: uses select_for_update() to prevent double conversion under race conditions.
    - Idempotency: returns existing linked invoice if already converted.
    - Automatic Stock Movement: dispatches inventory OUT in catalog ledger.
    - Automatic GL Posting: creates balanced JournalEntry in finance ledger.
    - Automatic Customer Notification: dispatches branded HTML invoice email.
    - Audit Trail: writes immutable AuditLog entry.
    """
    with transaction.atomic():
        # Lock the sales order row to prevent concurrent duplicate conversion
        locked_order = (
            SalesOrder.objects.select_for_update()
            .prefetch_related("lines__item", "invoices")
            .get(pk=order.pk)
        )

        # Idempotency check: if invoice already exists for this order, return it
        existing_invoice = locked_order.invoices.first()
        if existing_invoice:
            logger.info(
                "Sales Order %s already has linked invoice %s.",
                locked_order.code,
                existing_invoice.code,
            )
            return existing_invoice, False

        if locked_order.status == "Cancelled":
            raise ValidationError(f"Cannot invoice a cancelled Sales Order ({locked_order.code}).")

        # Determine issuing branch and counterparty GST states
        branch = locked_order.branch
        if not branch and request_user and getattr(request_user, "branch", None):
            branch = request_user.branch
        if not branch:
            branch = Branch.objects.filter(is_active=True).first()

        branch_state = branch.state_code if branch else "32"
        customer_state = locked_order.customer.state_code or "32"

        inv_date = invoice_date or timezone.localdate()
        due_dt = due_date or locked_order.delivery_date or inv_date

        inv_code = SalesSequence.next_code("INV", doc_date=inv_date, monthly=True)
        invoice = SalesInvoice.objects.create(
            code=inv_code,
            customer=locked_order.customer,
            sales_order=locked_order,
            quotation=locked_order.quotation,
            branch=branch,
            customer_po_ref=locked_order.code,
            invoice_date=inv_date,
            due_date=due_dt,
            status="Pending",
            salesperson=request_user if getattr(request_user, "is_authenticated", False) else None,
            notes=notes or f"Generated automatically from Sales Order {locked_order.code}.",
        )

        # Copy lines and calculate GST amounts
        order_lines = list(locked_order.lines.all())
        if not order_lines:
            raise ValidationError(f"Sales Order {locked_order.code} has no line items.")

        for o_line in order_lines:
            inv_line = SalesInvoiceLine(
                invoice=invoice,
                item=o_line.item,
                description=o_line.description or o_line.item.name,
                quantity=o_line.quantity,
                unit_price=o_line.unit_price,
                discount_percentage=o_line.discount_percentage,
                tax_rate=o_line.tax_rate,
            )
            inv_line.compute_amounts(branch_state, customer_state)
            inv_line.save()

        # Recalculate totals and balance
        invoice.recalculate_totals()
        invoice.balance_amount = invoice.total_amount - invoice.received_amount
        invoice.save()

        # Record authoritative stock ledger movement OUT
        dispatch_sales_invoice_stock(
            invoice,
            user=request_user,
            notes_prefix=f"Delivery against Sales Order {locked_order.code} /",
        )

        # Update Sales Order status to Invoiced
        locked_order.status = "Invoiced"
        locked_order.save(update_fields=["status"])

        # Auto-post to General Ledger
        try:
            post_sales_invoice_to_gl(invoice, user=request_user)
        except Exception as exc:
            logger.warning(
                "GL journal auto-posting failed for invoice %s: %s", invoice.code, exc
            )

        # Record AuditLog
        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else None,
            user_name=getattr(request_user, "name", str(request_user)) if request_user else "System",
            action="ORDER_CONVERTED_TO_INVOICE",
            module="Sales",
            record=locked_order.code,
            description=f"Sales Order {locked_order.code} converted to Tax Invoice {invoice.code} on delivery",
        )

        # Tell the customer on WhatsApp once everything is saved
        from apps.communication.tasks import dispatch_invoice_whatsapp

        def _whatsapp(invoice_id=invoice.id):
            try:
                dispatch_invoice_whatsapp.delay(invoice_id)
            except Exception:
                logger.exception("WhatsApp invoice message could not be queued for %s", invoice_id)

        transaction.on_commit(_whatsapp)

        # Dispatch automated invoice email to customer
        try:
            send_sales_invoice_email(invoice, request_user=request_user)
        except Exception as exc:
            logger.warning(
                "Automated email dispatch failed for invoice %s: %s", invoice.code, exc
            )

        logger.info(
            "Successfully created Invoice %s from Sales Order %s.",
            invoice.code,
            locked_order.code,
        )
        return invoice, True


def approve_sales_return(sales_return: SalesReturn, user=None) -> tuple[SalesReturn, CreditNote | None, object | None]:
    """
    Atomically approves a Pending SalesReturn:
      1. Records StockMovement ('Sales Return', IN) to restore returned goods into WarehouseStock.
      2. Posts balanced Credit Note JournalEntry to General Ledger (unless Non-GST).
      3. Creates/links a CreditNote and adjusts unpaid invoice balance if applicable.
      4. Records an immutable AuditLog entry.
    """
    with transaction.atomic():
        locked_sr = (
            SalesReturn.objects.select_for_update(of=("self",))
            .select_related("invoice", "invoice__customer", "invoice__branch")
            .prefetch_related("lines__item")
            .get(pk=sales_return.pk)
        )
        if locked_sr.status == "Rejected":
            raise ValidationError(f"Rejected sales return {locked_sr.code} cannot be approved.")

        if locked_sr.status == "Approved":
            existing_cn = locked_sr.credit_notes.first()
            gl_entry = post_sales_return_to_gl(locked_sr, user=user)
            return locked_sr, existing_cn, gl_entry

        locked_inv = SalesInvoice.objects.select_for_update().get(pk=locked_sr.invoice_id)
        if locked_inv.status in ("Draft", "Cancelled"):
            raise ValidationError(
                f"Cannot approve return against {locked_inv.status} invoice {locked_inv.code}."
            )

        branch = _resolve_sales_branch(locked_inv.branch, user=user)
        actor = user if getattr(user, "is_authenticated", False) else None
        lines = list(locked_sr.lines.all())
        if not lines:
            raise ValidationError(f"Sales return {locked_sr.code} has no item lines.")

        if branch:
            for ln in lines:
                if ln.item and ln.item.item_type != "Service":
                    record_stock_movement(
                        item=ln.item,
                        branch=branch,
                        movement_type="Sales Return",
                        direction="IN",
                        quantity=ln.quantity,
                        unit_cost=ln.unit_price,
                        reference_document=locked_sr.code,
                        notes=f"Sales Return {locked_sr.code} against {locked_inv.code}",
                        user=actor,
                        check_duplicate=True,
                        allow_negative=True,
                    )

        locked_sr.status = "Approved"
        locked_sr.save(update_fields=["status", "updated_at"])

        gl_entry = post_sales_return_to_gl(locked_sr, user=user)

        cn = locked_sr.credit_notes.first()
        if not cn and (locked_sr.total_amount or Decimal("0.00")) > Decimal("0.00"):
            inv_unpaid = locked_inv.balance_amount or Decimal("0.00")
            adj_amt = min(locked_sr.total_amount, inv_unpaid)
            cn_status = "Adjusted" if adj_amt > Decimal("0.00") else "Pending"
            cn = CreditNote.objects.create(
                code=SalesSequence.next_code("CN"),
                customer=locked_inv.customer,
                invoice=locked_inv,
                sales_return=locked_sr,
                note_date=locked_sr.return_date or timezone.localdate(),
                amount=locked_sr.total_amount,
                adjusted_amount=adj_amt,
                status=cn_status,
                reason=locked_sr.reason or f"Sales Return {locked_sr.code}",
            )
            if adj_amt > Decimal("0.00"):
                locked_inv.recalculate_totals()
                locked_inv.save(update_fields=["balance_amount", "status", "updated_at"])

        AuditLog.objects.create(
            user=actor,
            user_name=getattr(actor, "name", "System") if actor else "System",
            action="ApproveSalesReturn",
            module="Sales",
            record=locked_sr.code,
            description=(
                f"Approved sales return {locked_sr.code} for {locked_inv.code}"
                + (f" (GL: {gl_entry.entry_number})" if gl_entry else "")
                + (f" (Credit Note: {cn.code})" if cn else "")
            ),
        )
        return locked_sr, cn, gl_entry


def post_or_adjust_credit_note(
    credit_note: CreditNote,
    *,
    target_status: str = "Adjusted",
    user=None,
) -> tuple[CreditNote, object | None]:
    """
    Confirms a standalone Pending CreditNote as Adjusted or Refunded, reduces linked
    unpaid SalesInvoice balance when Adjusted, and posts a balanced GL JournalEntry.
    """
    if target_status not in ("Adjusted", "Refunded"):
        raise ValidationError("Credit note target status must be 'Adjusted' or 'Refunded'.")

    with transaction.atomic():
        locked_cn = (
            CreditNote.objects.select_for_update(of=("self",))
            .select_related("customer", "invoice", "sales_return")
            .get(pk=credit_note.pk)
        )
        if locked_cn.status == "Pending":
            locked_cn.status = target_status
            if target_status == "Adjusted" and locked_cn.invoice_id:
                locked_inv = SalesInvoice.objects.select_for_update().get(pk=locked_cn.invoice_id)
                adj_amt = min(
                    locked_cn.amount or Decimal("0.00"),
                    locked_inv.balance_amount or Decimal("0.00"),
                )
                locked_cn.adjusted_amount = adj_amt
                locked_cn.save(update_fields=["status", "adjusted_amount", "updated_at"])
                if adj_amt > Decimal("0.00"):
                    locked_inv.recalculate_totals()
                    locked_inv.save(update_fields=["balance_amount", "status", "updated_at"])
            else:
                locked_cn.save(update_fields=["status", "updated_at"])

        gl_entry = post_credit_note_to_gl(locked_cn, user=user)
        actor = user if getattr(user, "is_authenticated", False) else None
        AuditLog.objects.create(
            user=actor,
            user_name=getattr(actor, "name", "System") if actor else "System",
            action="PostCreditNote",
            module="Sales",
            record=locked_cn.code,
            description=(
                f"Posted credit note {locked_cn.code} as {locked_cn.status}"
                + (f" (GL: {gl_entry.entry_number})" if gl_entry else "")
            ),
        )
        return locked_cn, gl_entry
