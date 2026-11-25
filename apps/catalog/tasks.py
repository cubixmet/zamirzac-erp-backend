"""
Celery scheduled tasks for the Catalog & Inventory module.
Includes weekly/daily stock advisory dispatches for low stock and dead stock.
Conforms strictly to AI_DEVELOPMENT_RULES.md.
"""

import logging
from celery import shared_task
from apps.core.models import SystemSetting
from apps.catalog.stock_alert_service import dispatch_inventory_stock_alerts_email

logger = logging.getLogger(__name__)


@shared_task(bind=True, name="apps.catalog.tasks.dispatch_inventory_stock_alerts_task", max_retries=3)
def dispatch_inventory_stock_alerts_task(self, force=False):
    """
    Scheduled task (Celery Beat) running weekly (or daily) to identify low stock items
    and dead stock items (idle for 6 months / 180 days) and dispatch HTML advisory emails.
    """
    inv_setting = SystemSetting.objects.filter(section="inventory").first()
    setting_data = inv_setting.data if inv_setting and inv_setting.data else {}

    auto_enabled = setting_data.get("send_stock_alert_emails", True)
    if not auto_enabled and not force:
        logger.info("Inventory stock alert emails are disabled in Inventory Settings; skipping.")
        return {"skipped": True, "reason": "send_stock_alert_emails is disabled"}

    dead_stock_days = int(setting_data.get("dead_stock_days", 180))
    logger.info("Executing automated inventory stock alert dispatch (dead_stock_days=%d)...", dead_stock_days)

    try:
        return dispatch_inventory_stock_alerts_email(dead_stock_days=dead_stock_days)
    except Exception as exc:
        logger.exception("Failed inventory stock alerts dispatch: %s", exc)
        raise self.retry(exc=exc, countdown=120)
