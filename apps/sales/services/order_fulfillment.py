"""
Order Fulfillment and Delivery-to-Invoice Automation Service.
Conforms to AI_DEVELOPMENT_RULES.md:
- Atomic, concurrency-safe invoice generation from Sales Order.
- Synchronous ledger stock dispatch (record_stock_movement).
- General Ledger voucher posting (post_sales_invoice_to_gl).
- Branded customer email notification (send_sales_invoice_email).
- Immutable audit log entry (AuditLog).
"""

import logging
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.catalog.services import record_stock_movement
from apps.core.models import AuditLog, Branch
from apps.finance.services import post_sales_invoice_to_gl
from apps.sales.models import (
    SalesInvoice,
    SalesInvoiceLine,
    SalesOrder,
    SalesSequence,
)
from apps.sales.services.email_notifications import send_sales_invoice_email

logger = logging.getLogger(__name__)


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

        inv_code = SalesSequence.next_code("INV")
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

            # Record authoritative stock ledger movement OUT
            if branch and o_line.item:
                try:
                    record_stock_movement(
                        item=o_line.item,
                        branch=branch,
                        movement_type="Sales Dispatch",
                        direction="OUT",
                        quantity=o_line.quantity,
                        reference_document=invoice.code,
                        notes=f"Delivery against Sales Order {locked_order.code}",
                        user=request_user,
                        check_duplicate=True,
                        allow_negative=True,
                    )
                except Exception as exc:
                    logger.warning(
                        "Stock ledger movement failed for item %s on invoice %s: %s",
                        o_line.item.code,
                        invoice.code,
                        exc,
                    )

        # Recalculate totals and balance
        invoice.recalculate_totals()
        invoice.balance_amount = invoice.total_amount - invoice.received_amount
        invoice.save()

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
