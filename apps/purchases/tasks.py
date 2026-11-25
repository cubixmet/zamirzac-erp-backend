"""
Celery background tasks for the Procurement & Purchases module.
Conforms strictly to AI_DEVELOPMENT_RULES.md.
"""

import logging
from celery import shared_task
from apps.purchases.models import PurchaseBill, PurchaseOrder
from apps.purchases.services.email_notifications import (
    send_bill_remittance_advice_email,
    send_purchase_order_email,
)

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=3)
def async_send_purchase_order_email(self, order_id, recipient_email=None):
    """Asynchronously dispatches a Purchase Order email to a supplier."""
    try:
        order = PurchaseOrder.objects.get(pk=order_id)
        return send_purchase_order_email(order, recipient_email=recipient_email)
    except PurchaseOrder.DoesNotExist:
        logger.error("Purchase Order ID %s does not exist for async email dispatch.", order_id)
        return {"success": False, "error": "ORDER_NOT_FOUND"}
    except Exception as exc:
        logger.exception("Failed async dispatch of purchase order %s: %s", order_id, exc)
        raise self.retry(exc=exc, countdown=30)


@shared_task(bind=True, max_retries=3)
def async_send_bill_remittance_email(self, bill_id, payment_details=None, recipient_email=None):
    """Asynchronously dispatches a Payment Remittance Advice email to a supplier."""
    try:
        bill = PurchaseBill.objects.get(pk=bill_id)
        return send_bill_remittance_advice_email(
            bill, payment_details=payment_details, recipient_email=recipient_email
        )
    except PurchaseBill.DoesNotExist:
        logger.error("Purchase Bill ID %s does not exist for async remittance dispatch.", bill_id)
        return {"success": False, "error": "BILL_NOT_FOUND"}
    except Exception as exc:
        logger.exception("Failed async dispatch of remittance advice for %s: %s", bill_id, exc)
        raise self.retry(exc=exc, countdown=30)
