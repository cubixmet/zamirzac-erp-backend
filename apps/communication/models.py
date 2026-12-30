"""
Communication and WhatsApp Automation domain models.
Adheres strictly to AI_DEVELOPMENT_RULES.md:
- Fully supports Meta WhatsApp Cloud API HSM templates, delivery tracking, and idempotency.
- Integrates with ERP sales invoices, customer receipts, and overdue payment workflows.
"""

import logging

from django.db import models
from django.utils import timezone

from apps.common.models import BaseERPModel

logger = logging.getLogger(__name__)


class MessageTemplate(BaseERPModel):
    """
    Reusable message templates for WhatsApp and Email notifications.
    Supports Meta WhatsApp Business HSM templates with placeholder substitution.
    """

    CHANNEL_CHOICES = [
        ("WhatsApp", "WhatsApp"),
        ("Email", "Email"),
        ("Both", "Both"),
    ]
    CATEGORY_CHOICES = [
        ("Invoice", "Invoice"),
        ("Payment reminder", "Payment reminder"),
        ("Payment received", "Payment received"),
        ("Quotation", "Quotation"),
        ("Order update", "Order update"),
        ("Delivery", "Delivery"),
        ("Greeting", "Greeting"),
        ("General notification", "General notification"),
    ]
    META_CATEGORY_CHOICES = [
        ("UTILITY", "Utility"),
        ("MARKETING", "Marketing"),
        ("AUTHENTICATION", "Authentication"),
    ]
    META_STATUS_CHOICES = [
        ("APPROVED", "Approved"),
        ("PENDING", "Pending Approval"),
        ("REJECTED", "Rejected"),
        ("LOCAL_ONLY", "Local Template / Unsynced"),
    ]

    code = models.CharField(
        max_length=30, unique=True, db_index=True, help_text="Template identifier (e.g. TPL-01)"
    )
    name = models.CharField(max_length=150, help_text="Display title for template")
    category = models.CharField(max_length=50, choices=CATEGORY_CHOICES, default="General notification")
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES, default="Both")
    meta_template_name = models.CharField(
        max_length=150, blank=True, help_text="Approved Meta HSM template name (e.g. zamirzac_invoice_v1)"
    )
    meta_category = models.CharField(
        max_length=30, choices=META_CATEGORY_CHOICES, default="UTILITY"
    )
    language = models.CharField(max_length=10, default="en_US", help_text="Template language code")
    subject = models.CharField(
        max_length=255, blank=True, help_text="Subject line for Email notifications"
    )
    body = models.TextField(
        help_text="Message body template containing placeholders like {{customer_name}}, {{amount}}, etc."
    )
    meta_status = models.CharField(
        max_length=30, choices=META_STATUS_CHOICES, default="LOCAL_ONLY"
    )
    is_active = models.BooleanField(default=True, db_index=True)
    uses_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["code"]
        verbose_name = "Message Template"
        verbose_name_plural = "Message Templates"

    def __str__(self):
        return f"{self.code} - {self.name} ({self.channel})"


class AutomationRule(BaseERPModel):
    """
    Automated notification trigger configuration rules.
    Governs when, via which channel, and with what template notifications are dispatched.
    """

    TRIGGER_CHOICES = [
        ("invoice_created", "Invoice Created"),
        ("payment_received", "Payment Received"),
        ("order_status_changed", "Order Status Changed"),
        ("invoice_due_offset", "Invoice Due Date Schedule"),
        ("production_status_changed", "Production Status Changed"),
        ("dispatch_created", "Dispatch Created"),
        ("birthday", "Birthday / Anniversary"),
        ("quotation_follow_up", "Quotation Follow-up"),
    ]
    CHANNEL_CHOICES = [
        ("WhatsApp", "WhatsApp"),
        ("Email", "Email"),
        ("Both", "Both"),
    ]

    code = models.CharField(max_length=30, unique=True, db_index=True, help_text="e.g. AUT-01")
    name = models.CharField(max_length=150)
    trigger_event = models.CharField(max_length=50, choices=TRIGGER_CHOICES, db_index=True)
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES, default="Both")
    template = models.ForeignKey(
        MessageTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name="automation_rules"
    )
    offset_days = models.IntegerField(
        default=0, help_text="Days relative to target date (e.g. -3 for 3 days before due, +5 for overdue)"
    )
    is_active = models.BooleanField(default=True, db_index=True)
    runs_count = models.PositiveIntegerField(default=0)
    last_run_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["code"]
        verbose_name = "Automation Rule"
        verbose_name_plural = "Automation Rules"

    def __str__(self):
        return f"{self.code} - {self.name} ({'Active' if self.is_active else 'Paused'})"


class WhatsAppMessage(BaseERPModel):
    """
    Unified communication message record tracking outbound & inbound WhatsApp and Email messages.
    Supports real-time delivery status lifecycle: Draft -> Queued -> Sent -> Delivered -> Read (or Failed).
    """

    STATUS_CHOICES = [
        ("Draft", "Draft"),
        ("Scheduled", "Scheduled"),
        ("Queued", "Queued"),
        ("Sending", "Sending"),
        ("Sent", "Sent"),
        ("Delivered", "Delivered"),
        ("Read", "Read"),
        ("Failed", "Failed"),
        ("Cancelled", "Cancelled"),
    ]
    CHANNEL_CHOICES = [
        ("WhatsApp", "WhatsApp"),
        ("Email", "Email"),
    ]
    DIRECTION_CHOICES = [
        ("Outbound", "Outbound"),
        ("Inbound", "Inbound"),
    ]

    code = models.CharField(max_length=40, unique=True, db_index=True, help_text="e.g. MSG-88401")
    channel = models.CharField(max_length=20, choices=CHANNEL_CHOICES, default="WhatsApp", db_index=True)
    direction = models.CharField(max_length=20, choices=DIRECTION_CHOICES, default="Outbound")
    recipient_name = models.CharField(max_length=200, help_text="Contact person or customer institution name")
    recipient_phone = models.CharField(max_length=40, blank=True, help_text="Destination phone number in E.164")
    recipient_email = models.EmailField(blank=True)
    customer = models.ForeignKey(
        "parties.Customer", on_delete=models.SET_NULL, null=True, blank=True, related_name="whatsapp_messages"
    )
    message_type = models.CharField(max_length=50, default="General notification")
    trigger_type = models.CharField(max_length=50, default="Manual")
    document_reference = models.CharField(max_length=60, blank=True, db_index=True, help_text="e.g. INV-2610")
    template = models.ForeignKey(
        MessageTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name="messages"
    )
    body = models.TextField(help_text="Rendered message text")
    provider_message_id = models.CharField(
        max_length=150, blank=True, null=True, db_index=True, help_text="Meta Graph API wamid"
    )
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="Queued", db_index=True)
    scheduled_at = models.DateTimeField(null=True, blank=True, db_index=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=60, blank=True)
    error_message = models.TextField(blank=True)
    retry_count = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "WhatsApp Message"
        verbose_name_plural = "WhatsApp Messages"

    def __str__(self):
        return f"{self.code} to {self.recipient_name} ({self.status})"


class WebhookEventLog(BaseERPModel):
    """
    Immutable audit log for inbound Meta WhatsApp webhooks.
    Guarantees idempotency and safe replay of status callbacks.
    """

    event_id = models.CharField(max_length=150, unique=True, db_index=True)
    event_type = models.CharField(max_length=60, default="message_status")
    payload = models.JSONField(default=dict)
    processed = models.BooleanField(default=False, db_index=True)
    processing_error = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Webhook Event Log"
        verbose_name_plural = "Webhook Event Logs"

    def __str__(self):
        return f"Webhook {self.event_id} ({'Processed' if self.processed else 'Pending'})"


class WhatsAppContact(models.Model):
    """What we know about a phone number: when it last wrote to us and whether it replied STOP."""

    phone = models.CharField(max_length=20, unique=True, help_text="Digits only, with country code")
    last_inbound_at = models.DateTimeField(null=True, blank=True)
    opted_out_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.phone


class WhatsAppChannelState(models.Model):
    """Single row: whether WhatsApp sending is paused, and why."""

    paused = models.BooleanField(default=False)
    paused_until = models.DateTimeField(null=True, blank=True, help_text="Blank: until someone resumes it")
    reason = models.CharField(max_length=255, blank=True)

    def __str__(self):
        return f"Paused: {self.reason}" if self.is_paused else "Active"

    @classmethod
    def current(cls):
        return cls.objects.filter(pk=1).first() or cls(pk=1)

    @property
    def is_paused(self) -> bool:
        return self.paused and (self.paused_until is None or self.paused_until > timezone.now())

    @classmethod
    def pause(cls, reason: str, until=None) -> None:
        state = cls.current()
        if state.is_paused and state.paused_until is None:
            return  # already stopped until a person looks at it
        state.paused, state.paused_until, state.reason = True, until, reason[:255]
        state.save()
        logger.error("WhatsApp sending paused: %s", reason)
        from apps.core.models import Notification

        Notification.objects.create(
            user=None, category="Automation", title="WhatsApp sending is paused", body=reason[:400], link="/automation/whatsapp"
        )

    @classmethod
    def resume(cls) -> None:
        cls.objects.filter(pk=1).update(paused=False, paused_until=None, reason="")
