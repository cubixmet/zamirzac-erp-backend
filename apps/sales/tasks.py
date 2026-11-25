"""
Celery background tasks for the Sales module.
Includes scheduled batch payment overdue reminders and asynchronous email delivery.
Conforms strictly to AI_DEVELOPMENT_RULES.md.
"""

import logging
from decimal import Decimal
from celery import shared_task
from apps.sales.models import CustomerPayment, SalesInvoice
from apps.sales.services.email_notifications import (
    send_batch_payment_reminders,
    send_customer_payment_receipt_email,
    send_payment_reminder_email,
    send_sales_invoice_email,
)

logger = logging.getLogger(__name__)


@shared_task(bind=True, name="apps.sales.tasks.dispatch_overdue_payment_reminders", max_retries=3)
def dispatch_overdue_payment_reminders(self, min_balance=1.00):
    """
    Scheduled task (Celery Beat) running daily to automatically identify all
    overdue sales invoices and dispatch branded reminder notifications.
    Respects auto_payment_reminder switch and payment_reminder_frequency_days gap.
    """
    from apps.core.models import SystemSetting

    sales_setting = SystemSetting.objects.filter(section="sales").first()
    setting_data = sales_setting.data if sales_setting and sales_setting.data else {}

    auto_enabled = setting_data.get("auto_payment_reminder", True)
    if not auto_enabled:
        logger.info("Automated daily overdue payment reminders are disabled in Sales Settings; skipping.")
        return {"skipped": True, "reason": "auto_payment_reminder is disabled"}

    frequency_days = setting_data.get("payment_reminder_frequency_days", 7)
    configured_min = setting_data.get("payment_reminder_min_balance", min_balance)

    logger.info(
        "Starting automated overdue payment reminders (min_balance=%s, frequency_gap=%s days)...",
        configured_min,
        frequency_days,
    )
    try:
        results = send_batch_payment_reminders(
            min_balance=Decimal(str(configured_min)),
            frequency_days=frequency_days,
            only_overdue=True,
        )
        try:
            from apps.communication.tasks import dispatch_overdue_reminders_whatsapp
            dispatch_overdue_reminders_whatsapp.delay(min_balance=str(configured_min))
        except Exception:
            pass
        logger.info(
            "Overdue payment reminders completed: %d sent, %d failed out of %d eligible.",
            results.get("sent_count", 0),
            results.get("failed_count", 0),
            results.get("total_eligible", 0),
        )
        return results
    except Exception as exc:
        logger.exception("Error during automated overdue reminders batch: %s", exc)
        raise self.retry(exc=exc, countdown=60)


@shared_task(bind=True, max_retries=3)
def async_send_sales_invoice_email(self, invoice_id, recipient_email=None):
    """Asynchronously dispatches a Tax Invoice email."""
    try:
        invoice = SalesInvoice.objects.get(pk=invoice_id)
        # Prevent accidental duplicate emails on task retries or repeated triggers
        from apps.core.models import AuditLog
        if not recipient_email and AuditLog.objects.filter(
            module="Sales", record=invoice.code, action="EMAIL_SENT"
        ).exists():
            logger.info("Invoice %s email already sent; skipping duplicate dispatch.", invoice.code)
            return {"success": True, "skipped": True, "message": "Email already dispatched."}

        return send_sales_invoice_email(invoice, recipient_email=recipient_email)
    except SalesInvoice.DoesNotExist:
        logger.error("Invoice ID %s does not exist for async email dispatch.", invoice_id)
        return {"success": False, "error": "INVOICE_NOT_FOUND"}
    except Exception as exc:
        logger.exception("Failed async dispatch of invoice %s: %s", invoice_id, exc)
        raise self.retry(exc=exc, countdown=30)


@shared_task(bind=True, max_retries=3)
def async_send_payment_receipt_email(self, payment_id, recipient_email=None):
    """Asynchronously dispatches a Customer Payment Receipt email."""
    try:
        payment = CustomerPayment.objects.get(pk=payment_id)
        return send_customer_payment_receipt_email(payment, recipient_email=recipient_email)
    except CustomerPayment.DoesNotExist:
        logger.error("Payment ID %s does not exist for async receipt dispatch.", payment_id)
        return {"success": False, "error": "PAYMENT_NOT_FOUND"}
    except Exception as exc:
        logger.exception("Failed async dispatch of payment receipt %s: %s", payment_id, exc)
        raise self.retry(exc=exc, countdown=30)


@shared_task(bind=True, max_retries=3)
def async_send_payment_reminder_email(self, invoice_id, recipient_email=None):
    """Asynchronously dispatches a single payment overdue reminder."""
    try:
        invoice = SalesInvoice.objects.get(pk=invoice_id)
        return send_payment_reminder_email(invoice, recipient_email=recipient_email)
    except SalesInvoice.DoesNotExist:
        logger.error("Invoice ID %s does not exist for async reminder dispatch.", invoice_id)
        return {"success": False, "error": "INVOICE_NOT_FOUND"}
    except Exception as exc:
        logger.exception("Failed async dispatch of payment reminder for %s: %s", invoice_id, exc)
        raise self.retry(exc=exc, countdown=30)


@shared_task(bind=True, name="apps.sales.tasks.dispatch_monthly_gstr_return_task", max_retries=3)
def dispatch_monthly_gstr_return_task(self, force=False):
    """
    Scheduled task (Celery Beat) running daily to automatically check and dispatch
    monthly statutory GSTR-1 and GSTR-3B filings to CA/Finance emails on the configured day of month.
    """
    from apps.core.models import SystemSetting
    from django.utils import timezone
    from apps.finance.gstr_service import dispatch_monthly_gstr_email

    gst_setting = SystemSetting.objects.filter(section="gst").first()
    setting_data = gst_setting.data if gst_setting and gst_setting.data else {}

    auto_enabled = setting_data.get("auto_email_gstr_monthly", False)
    if not auto_enabled and not force:
        logger.info("Automated monthly GSTR email dispatch is disabled in GST Settings; skipping.")
        return {"skipped": True, "reason": "auto_email_gstr_monthly is disabled"}

    dispatch_day = int(setting_data.get("gstr_dispatch_day", 10))
    today_day = timezone.localdate().day

    if today_day != dispatch_day and not force:
        logger.info("Today is day %d, but GSTR dispatch is configured for day %d; skipping.", today_day, dispatch_day)
        return {"skipped": True, "reason": f"Today ({today_day}) is not the configured dispatch day ({dispatch_day})"}

    logger.info("Executing statutory monthly GSTR return email dispatch...")
    try:
        return dispatch_monthly_gstr_email()
    except Exception as exc:
        logger.exception("Failed monthly GSTR email dispatch: %s", exc)
        raise self.retry(exc=exc, countdown=120)
