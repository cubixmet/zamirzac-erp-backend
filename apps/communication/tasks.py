"""
Celery asynchronous background tasks for WhatsApp and Communication module.
Adheres strictly to AI_DEVELOPMENT_RULES.md:
- Idempotency to prevent duplicate message dispatch.
- Robust retry with exponential backoff on transient errors.
- Never crashes web requests or database transactions.
"""

import logging
from decimal import Decimal
from celery import shared_task
from django.utils import timezone
from apps.communication.models import WhatsAppMessage, MessageTemplate, AutomationRule
from apps.communication.services.whatsapp import MetaWhatsAppClient, render_template_placeholders

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=3, name="apps.communication.tasks.dispatch_whatsapp_message")
def dispatch_whatsapp_message(self, message_id: int):
    """
    Asynchronously dispatches a queued WhatsApp message via Meta Cloud API or simulation.
    Ensures strict idempotency: skips already sent or delivered messages.
    """
    try:
        msg = WhatsAppMessage.objects.select_related("template", "customer").get(pk=message_id)
        if msg.status in ["Sent", "Delivered", "Read"]:
            logger.info("Message %s already in status %s; skipping duplicate dispatch.", msg.code, msg.status)
            return {"success": True, "skipped": True, "status": msg.status}

        msg.status = "Sending"
        msg.save(update_fields=["status"])

        client = MetaWhatsAppClient()
        template_name = msg.template.meta_template_name if (msg.template and msg.template.meta_template_name) else None
        res = client.send_message(
            to_phone=msg.recipient_phone,
            body=msg.body,
            template_name=template_name,
            language_code=getattr(msg.template, "language", "en_US") if msg.template else "en_US",
        )

        if res.get("success"):
            msg.status = "Sent"
            msg.provider_message_id = res.get("message_id")
            msg.dispatched_at = timezone.now()
            msg.error_code = ""
            msg.error_message = ""
            msg.metadata["simulated"] = res.get("simulated", False)
            msg.save(update_fields=["status", "provider_message_id", "dispatched_at", "error_code", "error_message", "metadata"])
            if msg.template:
                MessageTemplate.objects.filter(pk=msg.template.pk).update(uses_count=msg.template.uses_count + 1)
            return {"success": True, "message_id": msg.provider_message_id, "simulated": res.get("simulated", False)}
        else:
            msg.retry_count += 1
            msg.error_code = res.get("error_code", "DISPATCH_FAILED")
            msg.error_message = res.get("message", "Unknown error")
            if msg.error_code in ["INVALID_PHONE", "TEMPLATE_NOT_FOUND"] or msg.retry_count >= 3:
                msg.status = "Failed"
                msg.save(update_fields=["status", "retry_count", "error_code", "error_message"])
                return {"success": False, "error": msg.error_message, "final": True}
            else:
                msg.status = "Queued"
                msg.save(update_fields=["status", "retry_count", "error_code", "error_message"])
                raise self.retry(exc=Exception(msg.error_message), countdown=60 * msg.retry_count)
    except WhatsAppMessage.DoesNotExist:
        logger.error("WhatsAppMessage ID %s does not exist for dispatch.", message_id)
        return {"success": False, "error": "MESSAGE_NOT_FOUND"}
    except Exception as exc:
        logger.exception("Unexpected error dispatching WhatsApp message ID %s: %s", message_id, exc)
        raise self.retry(exc=exc, countdown=60)


@shared_task(name="apps.communication.tasks.dispatch_invoice_whatsapp")
def dispatch_invoice_whatsapp(invoice_id: int):
    """
    Constructs and queues a WhatsApp notification when a Sales Invoice is confirmed.
    """
    from apps.sales.models import SalesInvoice
    try:
        inv = SalesInvoice.objects.select_related("customer", "branch").get(pk=invoice_id)
        phone = getattr(inv.customer, "phone", "")
        if not phone:
            logger.info("Invoice %s customer %s has no phone number configured.", inv.code, inv.customer.name)
            return {"success": False, "reason": "NO_PHONE"}

        # Idempotency check: don't queue if already exists
        if WhatsAppMessage.objects.filter(document_reference=inv.code, message_type="Invoice").exists():
            return {"success": True, "skipped": True}

        from apps.core.models import Company
        company = Company.objects.first()
        company_name = company.name if company else "Zamirzac Solutions"

        body = (
            f"Dear {inv.customer.name},\n\n"
            f"Please find details for Tax Invoice *{inv.code}* for *₹{inv.total_amount:,.2f}*, "
            f"due on *{inv.due_date}*.\n\n"
            f"Thank you for your business.\n— {company_name}"
        )

        msg_code = f"MSG-INV-{inv.code}"
        template = MessageTemplate.objects.filter(category="Invoice", is_active=True).first()

        msg = WhatsAppMessage.objects.create(
            code=msg_code,
            channel="WhatsApp",
            direction="Outbound",
            recipient_name=inv.customer.name,
            recipient_phone=phone,
            customer=inv.customer,
            message_type="Invoice",
            trigger_type="Document event",
            document_reference=inv.code,
            template=template,
            body=body,
            status="Queued",
        )
        dispatch_whatsapp_message.delay(msg.id)
        return {"success": True, "message_id": msg.id}
    except SalesInvoice.DoesNotExist:
        return {"success": False, "error": "INVOICE_NOT_FOUND"}
    except Exception as exc:
        logger.exception("Error creating WhatsApp notification for invoice %s: %s", invoice_id, exc)
        return {"success": False, "error": str(exc)}


@shared_task(name="apps.communication.tasks.dispatch_payment_receipt_whatsapp")
def dispatch_payment_receipt_whatsapp(payment_id: int):
    """
    Constructs and queues a WhatsApp thank-you receipt when a Customer Payment is cleared.
    """
    from apps.sales.models import CustomerPayment
    try:
        pay = CustomerPayment.objects.select_related("customer", "invoice").get(pk=payment_id)
        phone = getattr(pay.customer, "phone", "")
        if not phone:
            return {"success": False, "reason": "NO_PHONE"}

        if WhatsAppMessage.objects.filter(document_reference=pay.code, message_type="Payment received").exists():
            return {"success": True, "skipped": True}

        from apps.core.models import Company
        company = Company.objects.first()
        company_name = company.name if company else "Zamirzac Solutions"
        inv_ref = pay.invoice.code if pay.invoice else "on account"

        body = (
            f"Thank you {pay.customer.name}! We have received payment of *₹{pay.amount:,.2f}* "
            f"against {inv_ref} (Receipt: {pay.code}).\n— {company_name}"
        )

        msg_code = f"MSG-PAY-{pay.code}"
        template = MessageTemplate.objects.filter(category="Payment received", is_active=True).first()

        msg = WhatsAppMessage.objects.create(
            code=msg_code,
            channel="WhatsApp",
            direction="Outbound",
            recipient_name=pay.customer.name,
            recipient_phone=phone,
            customer=pay.customer,
            message_type="Payment received",
            trigger_type="Document event",
            document_reference=pay.code,
            template=template,
            body=body,
            status="Queued",
        )
        dispatch_whatsapp_message.delay(msg.id)
        return {"success": True, "message_id": msg.id}
    except CustomerPayment.DoesNotExist:
        return {"success": False, "error": "PAYMENT_NOT_FOUND"}
    except Exception as exc:
        logger.exception("Error creating WhatsApp notification for payment %s: %s", payment_id, exc)
        return {"success": False, "error": str(exc)}


@shared_task(name="apps.communication.tasks.dispatch_overdue_reminders_whatsapp")
def dispatch_overdue_reminders_whatsapp(min_balance="1.00"):
    """
    Evaluates overdue and due invoices, queuing WhatsApp payment reminders.
    """
    from apps.sales.models import SalesInvoice
    from apps.core.models import Company
    company = Company.objects.first()
    company_name = company.name if company else "Zamirzac Solutions"

    min_bal = Decimal(str(min_balance))
    invoices = SalesInvoice.objects.filter(
        status__in=["Pending", "Partial", "Overdue"],
        balance_amount__gte=min_bal,
    ).select_related("customer")

    queued = 0
    today_str = timezone.localdate().strftime("%Y%m%d")

    for inv in invoices:
        phone = getattr(inv.customer, "phone", "")
        if not phone:
            continue

        # Prevent duplicate reminder on the same day for the same invoice
        day_ref = f"RM-{inv.code}-{today_str}"
        if WhatsAppMessage.objects.filter(code=day_ref).exists():
            continue

        body = (
            f"Namaskaram {inv.customer.name}, a gentle reminder that invoice *{inv.code}* "
            f"has an outstanding balance of *₹{inv.balance_amount:,.2f}* due on *{inv.due_date}*. "
            f"Kindly arrange payment.\n— {company_name}"
        )

        msg = WhatsAppMessage.objects.create(
            code=day_ref,
            channel="WhatsApp",
            direction="Outbound",
            recipient_name=inv.customer.name,
            recipient_phone=phone,
            customer=inv.customer,
            message_type="Payment reminder",
            trigger_type="Reminder rule",
            document_reference=inv.code,
            body=body,
            status="Queued",
        )
        dispatch_whatsapp_message.delay(msg.id)
        queued += 1

    logger.info("Queued %d WhatsApp payment reminders.", queued)
    return {"queued_count": queued, "eligible_invoices": invoices.count()}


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
    from datetime import timedelta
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
