"""
Celery asynchronous background tasks for WhatsApp and Communication module.
Adheres strictly to AI_DEVELOPMENT_RULES.md:
- Idempotency to prevent duplicate message dispatch.
- Robust retry with exponential backoff on transient errors.
- Never crashes web requests or database transactions.
"""

import logging
import urllib.request
from datetime import timedelta
from decimal import Decimal

from celery import shared_task
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.communication.models import AutomationRule, MessageTemplate, WhatsAppMessage
from apps.communication.services.automation import (
    RETRYABLE_CODES,
    blocked_reason,
    handle_error_code,
    queue_automatic_message,
    template_parameters,
)
from apps.communication.services.whatsapp import MetaWhatsAppClient

logger = logging.getLogger(__name__)


def _fail(msg, code, message):
    msg.status, msg.error_code, msg.error_message = "Failed", str(code)[:60], message
    msg.save(update_fields=["status", "error_code", "error_message", "retry_count"])
    return {"success": False, "error": message, "final": True}


@shared_task(
    bind=True, max_retries=3, rate_limit="20/m", name="apps.communication.tasks.dispatch_whatsapp_message"
)
def dispatch_whatsapp_message(self, message_id: int):
    """
    Sends one queued WhatsApp message. The status change to Sending is atomic, so a message
    that is queued twice is still sent once.
    """
    claimed = WhatsAppMessage.objects.filter(pk=message_id, status__in=["Queued", "Scheduled"]).update(status="Sending")
    msg = WhatsAppMessage.objects.select_related("template", "customer").filter(pk=message_id).first()
    if not msg:
        logger.error("WhatsAppMessage ID %s does not exist for dispatch.", message_id)
        return {"success": False, "error": "MESSAGE_NOT_FOUND"}
    if not claimed:
        return {"success": True, "skipped": True, "status": msg.status}
    if msg.channel != "WhatsApp":
        return _fail(msg, "WRONG_CHANNEL", "Only WhatsApp messages are sent from here.")
    blocked = blocked_reason(msg)
    if blocked:
        return _fail(msg, *blocked)

    components = None
    if msg.template:
        values = template_parameters(msg.template.body, (msg.metadata or {}).get("params", {})) or []
        if values:
            components = [{"type": "body", "parameters": [{"type": "text", "text": v} for v in values]}]
    try:
        res = MetaWhatsAppClient().send_message(
            to_phone=msg.recipient_phone,
            body=msg.body,
            template_name=msg.template.meta_template_name if msg.template else None,
            language_code=msg.template.language if msg.template else "en",
            components=components,
        )
    except Exception as exc:
        # The request may have reached Meta, so sending again could deliver it twice
        logger.exception("WhatsApp message %s: no clear answer from Meta.", msg.code)
        return _fail(msg, "NO_ANSWER", f"No clear answer from WhatsApp ({type(exc).__name__}). It may have been sent.")

    if res.get("success"):
        msg.status = "Sent"
        msg.provider_message_id = res.get("message_id")
        msg.dispatched_at = timezone.now()
        msg.error_code = ""
        msg.error_message = ""
        msg.metadata["simulated"] = res.get("simulated", False)
        msg.save(
            update_fields=["status", "provider_message_id", "dispatched_at", "error_code", "error_message", "metadata"]
        )
        if msg.template_id:
            MessageTemplate.objects.filter(pk=msg.template_id).update(uses_count=F("uses_count") + 1)
        return {"success": True, "message_id": msg.provider_message_id, "simulated": res.get("simulated", False)}

    code, message = str(res.get("error_code", "DISPATCH_FAILED")), res.get("message", "Unknown error")
    handle_error_code(code)
    if code in ("132001", "132015", "132016") and msg.template_id:
        MessageTemplate.objects.filter(pk=msg.template_id).update(meta_status="REJECTED")
    msg.retry_count += 1
    if (code in RETRYABLE_CODES or code == "CONNECTION_TIMEOUT") and self.request.retries < self.max_retries:
        msg.status, msg.error_code, msg.error_message = "Queued", code, message
        msg.save(update_fields=["status", "retry_count", "error_code", "error_message"])
        raise self.retry(exc=Exception(message), countdown=60 * 4**self.request.retries)
    return _fail(msg, code, message)


def _date(value) -> str:
    return value.strftime("%d %b %Y") if value else "On receipt"


def _money(value) -> str:
    return f"₹{value:,.2f}"


@shared_task(name="apps.communication.tasks.dispatch_invoice_whatsapp")
def dispatch_invoice_whatsapp(invoice_id: int):
    """Tells the customer about a new invoice."""
    from apps.sales.models import SalesInvoice

    inv = SalesInvoice.objects.select_related("customer").filter(pk=invoice_id, is_non_gst=False).first()
    if not inv:
        return {"success": False, "error": "INVOICE_NOT_FOUND"}
    return queue_automatic_message(
        event="invoice_created",
        customer=inv.customer,
        code=f"MSG-INV-{inv.code}",
        reference=inv.code,
        message_type="Invoice",
        params={
            "invoice_number": inv.code,
            "amount": _money(inv.total_amount),
            "due_date": _date(inv.due_date),
        },
    )


@shared_task(name="apps.communication.tasks.dispatch_payment_receipt_whatsapp")
def dispatch_payment_receipt_whatsapp(payment_id: int):
    """Thanks the customer for a cleared payment."""
    from apps.core.models import SystemSetting
    from apps.sales.models import CustomerPayment

    pay = CustomerPayment.objects.select_related("customer", "invoice").filter(pk=payment_id).first()
    if not pay or (pay.invoice and pay.invoice.is_non_gst):
        return {"success": False, "error": "PAYMENT_NOT_FOUND"}
    setting = SystemSetting.objects.filter(section="sales").first()
    if ((setting.data if setting else None) or {}).get("payment_receipt_channel") == "Email only":
        return {"success": False, "reason": "EMAIL_ONLY"}
    return queue_automatic_message(
        event="payment_received",
        customer=pay.customer,
        code=f"MSG-PAY-{pay.code}",
        reference=pay.code,
        message_type="Payment received",
        params={
            "amount": _money(pay.amount),
            "receipt_number": pay.code,
            "invoice_number": pay.invoice.code if pay.invoice else "your account",
        },
    )


ORDER_STATUS_TEXT = {
    "In production": "in production",
    "Ready to dispatch": "ready to dispatch",
    "Delivered": "delivered",
}


@shared_task(name="apps.communication.tasks.dispatch_order_status_whatsapp")
def dispatch_order_status_whatsapp(order_id: int, status: str):
    """Tells the customer that the order moved on. Each status is announced once."""
    from apps.sales.models import SalesOrder

    order = SalesOrder.objects.select_related("customer").filter(pk=order_id).first()
    if not order or status not in ORDER_STATUS_TEXT:
        return {"success": False, "reason": "NOTHING_TO_SEND"}
    return queue_automatic_message(
        event="order_status_changed",
        customer=order.customer,
        code=f"MSG-{order.code}-{status.split()[-1].upper()}",
        reference=order.code,
        message_type="Order update",
        params={"order_number": order.code, "order_status": ORDER_STATUS_TEXT[status]},
    )


def notify_order_status(order_id: int, status: str) -> None:
    """Queue an order update after the change is saved. Never breaks the save itself."""

    def _queue():
        try:
            dispatch_order_status_whatsapp.delay(order_id, status)
        except Exception:
            logger.exception("WhatsApp order update could not be queued for order %s", order_id)

    if status in ORDER_STATUS_TEXT:
        transaction.on_commit(_queue)


@shared_task(name="apps.communication.tasks.dispatch_overdue_reminders_whatsapp")
def dispatch_overdue_reminders_whatsapp():
    """
    Runs once a day. Reminds only on the days set in the active reminder rules (for example the
    due date and 3 and 10 days later), and only while money is still owed.
    """
    from apps.core.models import SystemSetting
    from apps.sales.models import SalesInvoice

    setting = SystemSetting.objects.filter(section="sales").first()
    data = (setting.data if setting else None) or {}
    if not data.get("auto_payment_reminder", True):
        return {"queued_count": 0, "reason": "DISABLED"}

    today = timezone.localdate()
    queued = 0
    offsets = AutomationRule.objects.filter(trigger_event="invoice_due_offset", is_active=True)
    for offset in set(offsets.values_list("offset_days", flat=True)):
        invoices = SalesInvoice.objects.filter(
            status__in=["Pending", "Partial", "Overdue"],
            is_non_gst=False,
            balance_amount__gte=Decimal(str(data.get("payment_reminder_min_balance") or 1)),
            due_date=today - timedelta(days=offset),
        ).select_related("customer")
        for inv in invoices:
            res = queue_automatic_message(
                event="invoice_due_offset",
                offset_days=offset,
                customer=inv.customer,
                code=f"RM-{inv.code}-{offset}",
                reference=inv.code,
                message_type="Payment reminder",
                params={
                    "invoice_number": inv.code,
                    "amount": _money(inv.balance_amount),
                    "due_date": _date(inv.due_date),
                },
            )
            queued += bool(res.get("message_id"))
    return {"queued_count": queued}


@shared_task(
    name="apps.communication.tasks.forward_whatsapp_webhook",
    autoretry_for=(OSError,),
    retry_backoff=30,
    max_retries=5,
)
def forward_whatsapp_webhook(url: str, body: str, signature: str):
    """Pass a signed Meta event on to another ERP that uses the same number."""
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": signature, "User-Agent": "erp-webhook"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10):
        return {"success": True}


@shared_task(name="apps.communication.tasks.sync_whatsapp_templates")
def sync_whatsapp_templates():
    """Read from Meta which templates are approved right now."""
    from apps.communication.services.templates import sync_templates

    return sync_templates() if MetaWhatsAppClient().is_configured else {"skipped": True}


@shared_task(name="apps.communication.tasks.dispatch_crm_meeting_reminders")
def dispatch_crm_meeting_reminders():
    """
    Daily task checking scheduled CRM follow-ups / meetings due today (or overdue)
    and generating in-app notifications + optional reminder emails.
    """
    from apps.core.models import Notification
    from apps.sales.models import SalesFollowUp

    now_local = timezone.localtime()
    today = now_local.date()
    due_items = SalesFollowUp.objects.filter(
        status__in=["Scheduled", "Overdue"],
        scheduled_date__lte=today,
        reminder_sent=False,
    ).select_related("lead", "quotation")

    notified = 0
    for fu in due_items:
        if not fu.is_due_now(now_local):
            continue
        time_part = f" at {fu.scheduled_time.strftime('%H:%M')}" if fu.scheduled_time else ""
        q_part = f" · {fu.quotation.code}" if fu.quotation else ""
        title = f"{fu.follow_up_type} reminder: {fu.customer}"
        Notification.objects.create(
            user=None,
            category="Automation",
            title=title,
            body=f"{fu.code}{q_part} scheduled on {fu.scheduled_date}{time_part} (Assigned: {fu.assigned}). {fu.notes}".strip()[:400],
            link="/crm/follow-ups",
        )
        fu.reminder_sent = True
        fu.save(update_fields=["reminder_sent", "updated_at"])
        notified += 1

    return {"reminders_dispatched": notified}


@shared_task(name="apps.communication.tasks.cleanup_old_audit_and_log_records")
def cleanup_old_audit_and_log_records():
    """
    Database storage optimization task:
    - Clears bulky raw payloads on processed WebhookEventLog older than 30 days.
    - Deletes read in-app notifications older than 30 days.
    - Prunes AuditLog rows older than configured retention window (default 365 days when audit_trail_years is enabled).
    """
    from apps.communication.models import WebhookEventLog
    from apps.core.models import AuditLog, Notification, SystemSetting

    now = timezone.now()
    cutoff_30 = now - timedelta(days=30)

    trimmed_webhooks = WebhookEventLog.objects.filter(
        processed=True,
        created_at__lt=cutoff_30,
    ).exclude(payload={}).update(payload={})

    deleted_notifs, _ = Notification.objects.filter(
        is_read=True,
        created_at__lt=cutoff_30,
    ).delete()

    sys_setting = SystemSetting.objects.filter(section="system").first()
    sys_data = sys_setting.data if sys_setting and isinstance(sys_setting.data, dict) else {}
    retention_days = int(sys_data.get("audit_retention_days") or (365 if sys_data.get("audit_trail_years", True) else 90))
    cutoff_audit = now - timedelta(days=max(30, retention_days))

    deleted_audits, _ = AuditLog.objects.filter(timestamp__lt=cutoff_audit).delete()

    return {
        "trimmed_webhook_payloads": trimmed_webhooks,
        "deleted_read_notifications": deleted_notifs,
        "deleted_expired_audits": deleted_audits,
    }
