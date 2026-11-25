"""
Inventory Stock Alerts Service for Zamirzac Solutions ERP.
Identifies:
1. Low Stock Items (stocks below minimum reorder threshold / kayiyanay reminders).
2. Dead Stock Items (unmoving inventory idle for 6 months / 180+ days with blocked capital value).
Dispatches branded HTML email notifications to warehouse managers and administrators.
Conforms strictly to AI_DEVELOPMENT_RULES.md.
"""

import logging
from decimal import Decimal
from datetime import timedelta
from django.conf import settings
from django.utils import timezone
from django.core.mail import EmailMultiAlternatives
from apps.catalog.models import Item
from apps.core.models import AuditLog, SystemSetting

logger = logging.getLogger(__name__)


def format_inr(val):
    try:
        amt = Decimal(str(val or 0))
        return f"₹{amt:,.2f}"
    except Exception:
        return f"₹{val}"


def compile_inventory_alerts(dead_stock_days=180):
    """
    Evaluates catalog items against reorder levels and idle days.
    Returns:
    - low_stock_items: list of items below min_stock_alert
    - dead_stock_items: list of items idle for >= dead_stock_days
    - total_blocked_value: sum of capital locked in dead stock
    """
    now = timezone.now()
    today = now.date()
    dead_stock_cutoff = now - timedelta(days=int(dead_stock_days))

    items = Item.objects.filter(status="Active").with_stock_analytics().select_related("category", "uom", "primary_supplier")

    low_stock_items = []
    dead_stock_items = []
    total_blocked_value = Decimal("0.00")

    for item in items:
        current_stock = item.annotated_current_stock or Decimal("0.0000")
        min_threshold = item.min_stock_alert or Decimal("0.00")
        cost = item.purchase_price or Decimal("0.00")
        last_movement = item.annotated_last_movement_at

        # 1. Low stock evaluation
        if min_threshold > Decimal("0.00") and current_stock <= min_threshold:
            urgency = "Out of Stock" if current_stock <= Decimal("0.0000") else "Low Stock"
            low_stock_items.append({
                "code": item.code,
                "name": item.name,
                "category": getattr(item.category, "name", "General"),
                "uom": getattr(item.uom, "code", "Nos"),
                "current_stock": current_stock,
                "min_alert": min_threshold,
                "supplier": getattr(item.primary_supplier, "name", "—"),
                "urgency": urgency,
            })

        # 2. Dead stock evaluation (must have positive stock and no movement for >= dead_stock_days)
        if current_stock > Decimal("0.0000"):
            is_dead = False
            days_idle = 0
            if last_movement is None:
                is_dead = True
                days_idle = (today - item.created_at.date()).days
                if days_idle < int(dead_stock_days):
                    # Created recently and never moved is not dead stock yet
                    is_dead = False
            elif last_movement <= dead_stock_cutoff:
                is_dead = True
                days_idle = (today - last_movement.date()).days

            if is_dead:
                blocked_val = round(current_stock * cost, 2)
                total_blocked_value += blocked_val
                dead_stock_items.append({
                    "code": item.code,
                    "name": item.name,
                    "category": getattr(item.category, "name", "General"),
                    "uom": getattr(item.uom, "code", "Nos"),
                    "current_stock": current_stock,
                    "unit_cost": cost,
                    "blocked_value": blocked_val,
                    "days_idle": days_idle,
                    "last_moved": last_movement.strftime("%d %b %Y") if last_movement else "Never",
                })

    # Sort dead stock by highest blocked value
    dead_stock_items.sort(key=lambda x: x["blocked_value"], reverse=True)
    # Sort low stock by urgency (Out of stock first)
    low_stock_items.sort(key=lambda x: (x["urgency"] != "Out of Stock", x["current_stock"]))

    return {
        "low_stock": low_stock_items,
        "dead_stock": dead_stock_items,
        "total_blocked_value": total_blocked_value,
        "dead_stock_threshold_days": dead_stock_days,
    }


def dispatch_inventory_stock_alerts_email(recipient_emails=None, dead_stock_days=None, request_user=None):
    """
    Compiles low-stock and dead-stock reports and emails designated stakeholders.
    """
    setting = SystemSetting.objects.filter(section="inventory").first()
    setting_data = setting.data if setting and setting.data else {}

    if dead_stock_days is None:
        try:
            dead_stock_days = int(setting_data.get("dead_stock_days", 180))
        except (ValueError, TypeError):
            dead_stock_days = 180

    if not recipient_emails:
        configured = setting_data.get("stock_alert_email_recipient", "")
        if configured:
            recipient_emails = [e.strip() for e in configured.replace(";", ",").split(",") if e.strip()]
        else:
            recipient_emails = ["store@zamirzac.com", "admin@zamirzac.com"]

    if not recipient_emails:
        return {"success": False, "error": "NO_RECIPIENTS", "message": "No recipient emails configured for inventory stock alerts."}

    data = compile_inventory_alerts(dead_stock_days)
    low_stock = data["low_stock"]
    dead_stock = data["dead_stock"]
    blocked_val = data["total_blocked_value"]

    if not low_stock and not dead_stock:
        logger.info("Inventory check clean: No low stock or dead stock items found.")
        return {
            "success": True,
            "low_stock_count": 0,
            "dead_stock_count": 0,
            "message": "Stock levels healthy; no low stock or dead stock alerts detected.",
        }

    company_name = getattr(settings, "COMPANY_NAME", "Zamirzac Solutions")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@zamirzac.com")
    subject = f"Inventory Alert: {len(low_stock)} Low Stock & {len(dead_stock)} Dead Stock Items — {company_name}"

    # Build low stock rows
    low_rows_html = ""
    for itm in low_stock[:15]:
        badge_bg = "#fee2e2" if itm["urgency"] == "Out of Stock" else "#fef3c7"
        badge_color = "#b91c1c" if itm["urgency"] == "Out of Stock" else "#b45309"
        low_rows_html += f"""
        <tr style="border-bottom: 1px solid #e2e8f0;">
            <td style="padding: 10px 8px; font-size: 13px;"><strong>{itm['code']}</strong><div style="font-size: 11px; color: #64748b;">{itm['name']}</div></td>
            <td style="padding: 10px 8px; font-size: 13px; text-align: center;">{itm['current_stock']} {itm['uom']}</td>
            <td style="padding: 10px 8px; font-size: 13px; text-align: center;">{itm['min_alert']} {itm['uom']}</td>
            <td style="padding: 10px 8px; font-size: 13px; text-align: center;"><span style="background: {badge_bg}; color: {badge_color}; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: 600;">{itm['urgency']}</span></td>
            <td style="padding: 10px 8px; font-size: 13px; color: #64748b;">{itm['supplier']}</td>
        </tr>
        """

    # Build dead stock rows
    dead_rows_html = ""
    for itm in dead_stock[:15]:
        dead_rows_html += f"""
        <tr style="border-bottom: 1px solid #e2e8f0;">
            <td style="padding: 10px 8px; font-size: 13px;"><strong>{itm['code']}</strong><div style="font-size: 11px; color: #64748b;">{itm['name']}</div></td>
            <td style="padding: 10px 8px; font-size: 13px; text-align: center;">{itm['current_stock']} {itm['uom']}</td>
            <td style="padding: 10px 8px; font-size: 13px; text-align: right;">{format_inr(itm['unit_cost'])}</td>
            <td style="padding: 10px 8px; font-size: 13px; text-align: right; font-weight: 700; color: #b91c1c;">{format_inr(itm['blocked_value'])}</td>
            <td style="padding: 10px 8px; font-size: 13px; text-align: center;"><span style="color: #64748b;">{itm['days_idle']} days</span></td>
        </tr>
        """

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"></head>
    <body style="font-family: 'Segoe UI', Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
        <div style="max-width: 680px; margin: 0 auto; background: #ffffff; border-radius: 8px; border: 1px solid #e2e8f0; overflow: hidden; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.05);">
            <!-- Header -->
            <div style="background-color: #7f1d1d; padding: 24px; color: #ffffff;">
                <h2 style="margin: 0; font-size: 20px; font-weight: 700; color: #ffffff;">{company_name}</h2>
                <p style="margin: 4px 0 0 0; font-size: 13px; color: #fecaca;">Automated Warehouse &amp; Stock Advisory</p>
            </div>

            <div style="padding: 24px;">
                <!-- Summary KPI bar -->
                <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom: 24px;">
                    <tr>
                        <td width="32%" style="background: #fef2f2; border: 1px solid #fecaca; border-radius: 6px; padding: 12px; text-align: center;">
                            <div style="font-size: 11px; font-weight: 600; color: #991b1b; text-transform: uppercase;">Low Stock Items</div>
                            <div style="font-size: 22px; font-weight: 800; color: #dc2626; margin-top: 4px;">{len(low_stock)}</div>
                            <div style="font-size: 11px; color: #64748b;">Needs procurement</div>
                        </td>
                        <td width="2%"></td>
                        <td width="32%" style="background: #fffbeb; border: 1px solid #fde68a; border-radius: 6px; padding: 12px; text-align: center;">
                            <div style="font-size: 11px; font-weight: 600; color: #92400e; text-transform: uppercase;">Dead Stock Items</div>
                            <div style="font-size: 22px; font-weight: 800; color: #d97706; margin-top: 4px;">{len(dead_stock)}</div>
                            <div style="font-size: 11px; color: #64748b;">Idle &ge; {dead_stock_days} days</div>
                        </td>
                        <td width="2%"></td>
                        <td width="32%" style="background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 12px; text-align: center;">
                            <div style="font-size: 11px; font-weight: 600; color: #334155; text-transform: uppercase;">Capital Blocked</div>
                            <div style="font-size: 20px; font-weight: 800; color: #0f172a; margin-top: 4px;">{format_inr(blocked_val)}</div>
                            <div style="font-size: 11px; color: #64748b;">In unmoving stock</div>
                        </td>
                    </tr>
                </table>

                <!-- Low Stock Section -->
                {f'''
                <div style="margin-bottom: 28px;">
                    <h3 style="margin: 0 0 10px 0; font-size: 15px; color: #dc2626; border-bottom: 2px solid #fee2e2; padding-bottom: 6px;">
                        Reorder / Low Stock Items ({len(low_stock)})
                    </h3>
                    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse: collapse;">
                        <tr style="background: #f1f5f9; font-size: 12px; font-weight: 600; color: #475569;">
                            <th align="left" style="padding: 8px;">Item / Code</th>
                            <th align="center" style="padding: 8px;">On Hand</th>
                            <th align="center" style="padding: 8px;">Min Alert</th>
                            <th align="center" style="padding: 8px;">Status</th>
                            <th align="left" style="padding: 8px;">Preferred Supplier</th>
                        </tr>
                        {low_rows_html}
                    </table>
                </div>
                ''' if low_stock else ''}

                <!-- Dead Stock Section -->
                {f'''
                <div style="margin-bottom: 24px;">
                    <h3 style="margin: 0 0 10px 0; font-size: 15px; color: #d97706; border-bottom: 2px solid #fef3c7; padding-bottom: 6px;">
                        Dead Stock / Unmoving Items (Idle &ge; {dead_stock_days} days) ({len(dead_stock)})
                    </h3>
                    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse: collapse;">
                        <tr style="background: #f1f5f9; font-size: 12px; font-weight: 600; color: #475569;">
                            <th align="left" style="padding: 8px;">Item / Code</th>
                            <th align="center" style="padding: 8px;">Holding Qty</th>
                            <th align="right" style="padding: 8px;">Unit Cost</th>
                            <th align="right" style="padding: 8px;">Blocked Capital</th>
                            <th align="center" style="padding: 8px;">Idle Period</th>
                        </tr>
                        {dead_rows_html}
                    </table>
                </div>
                ''' if dead_stock else ''}

                <div style="border-top: 1px solid #e2e8f0; padding-top: 16px; font-size: 11px; color: #94a3b8; text-align: center;">
                    Automated Inventory Health Advisory generated by {company_name} ERP.
                </div>
            </div>
        </div>
    </body>
    </html>
    """

    plain_content = f"""
INVENTORY ADVISORY: {len(low_stock)} LOW STOCK & {len(dead_stock)} DEAD STOCK ITEMS
{company_name}

1. LOW STOCK ({len(low_stock)} items):
{"".join([f"- {i['code']} ({i['name']}): {i['current_stock']} on-hand (Min alert: {i['min_alert']}) [{i['urgency']}]\n" for i in low_stock[:10]])}

2. DEAD STOCK ({len(dead_stock)} items idle for >= {dead_stock_days} days):
Total Capital Blocked: {format_inr(blocked_val)}
{"".join([f"- {i['code']} ({i['name']}): {i['current_stock']} qty | Blocked: {format_inr(i['blocked_value'])} | Idle: {i['days_idle']} days\n" for i in dead_stock[:10]])}

Please check ERP Inventory module to raise purchase orders or liquidate stagnant stock.
    """.strip()

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_content,
            from_email=from_email,
            to=recipient_emails,
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        logger.info("Successfully dispatched inventory stock alert email to %s", recipient_emails)
        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else None,
            user_name=getattr(request_user, "name", str(request_user)) if request_user else "System",
            action="STOCK_ALERT_EMAILED",
            module="Inventory",
            record=f"ALERTS-{timezone.localdate()}",
            description=f"Stock advisory ({len(low_stock)} low stock, {len(dead_stock)} dead stock, {format_inr(blocked_val)} blocked) emailed to {', '.join(recipient_emails)}",
        )
        return {
            "success": True,
            "low_stock_count": len(low_stock),
            "dead_stock_count": len(dead_stock),
            "blocked_value": str(blocked_val),
            "recipients": recipient_emails,
            "message": f"Inventory advisory dispatched to {', '.join(recipient_emails)}.",
        }
    except Exception as exc:
        logger.exception("Failed to dispatch stock alert email: %s", exc)
        return {
            "success": False,
            "error": "EMAIL_DISPATCH_FAILED",
            "message": f"Could not dispatch inventory alert email: {str(exc)}",
        }
