"""Templates and rules for the automatic WhatsApp messages. Nothing is sent until Meta approves them."""

from django.db import migrations

STOP = " Reply STOP to stop these messages."
TEMPLATES = [
    (
        "WA-INVOICE",
        "WhatsApp: invoice created",
        "Invoice",
        "erp_invoice_created_v1",
        "Hello {{customer_name}}, your invoice {{invoice_number}} from {{business}} for {{amount}} is ready. "
        "Due date: {{due_date}}." + STOP,
    ),
    (
        "WA-PAYMENT",
        "WhatsApp: payment received",
        "Payment received",
        "erp_payment_received_v1",
        "Hello {{customer_name}}, {{business}} has received your payment of {{amount}} for {{invoice_number}}. "
        "Receipt number: {{receipt_number}}. Thank you." + STOP,
    ),
    (
        "WA-REMINDER",
        "WhatsApp: payment reminder",
        "Payment reminder",
        "erp_payment_reminder_v1",
        "Hello {{customer_name}}, this is a reminder about invoice {{invoice_number}} from {{business}}. "
        "Balance: {{amount}}. Due date: {{due_date}}. If you have already paid, please ignore this message." + STOP,
    ),
    (
        "WA-ORDER",
        "WhatsApp: order update",
        "Order update",
        "erp_order_update_v1",
        "Hello {{customer_name}}, your order {{order_number}} from {{business}} is now {{order_status}}. "
        "Please contact us if you have any questions." + STOP,
    ),
]
RULES = [
    ("WA-INVOICE", "Invoice created", "invoice_created", "WA-INVOICE", 0),
    ("WA-PAYMENT", "Payment received", "payment_received", "WA-PAYMENT", 0),
    ("WA-ORDER", "Order in production, ready or delivered", "order_status_changed", "WA-ORDER", 0),
    ("WA-REMIND-0", "Payment reminder on the due date", "invoice_due_offset", "WA-REMINDER", 0),
    ("WA-REMIND-3", "Payment reminder 3 days late", "invoice_due_offset", "WA-REMINDER", 3),
    ("WA-REMIND-10", "Payment reminder 10 days late", "invoice_due_offset", "WA-REMINDER", 10),
]


def add(apps, schema_editor):
    template_model = apps.get_model("communication", "MessageTemplate")
    rule_model = apps.get_model("communication", "AutomationRule")
    templates = {}
    for code, name, category, meta_name, body in TEMPLATES:
        templates[code], _ = template_model.objects.get_or_create(
            code=code,
            defaults={
                "name": name,
                "category": category,
                "channel": "WhatsApp",
                "meta_template_name": meta_name,
                "language": "en",
                "body": body,
            },
        )
    for code, name, event, template, offset in RULES:
        rule_model.objects.get_or_create(
            code=code,
            defaults={
                "name": name,
                "trigger_event": event,
                "channel": "WhatsApp",
                "template": templates[template],
                "offset_days": offset,
            },
        )


class Migration(migrations.Migration):
    dependencies = [("communication", "0003_whatsapp_consent")]
    operations = [migrations.RunPython(add, migrations.RunPython.noop)]
