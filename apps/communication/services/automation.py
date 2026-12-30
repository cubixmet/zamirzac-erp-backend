"""
Rules that decide whether an automatic WhatsApp message may be sent.

Meta restricts numbers that people block or report, so nothing goes out unless the customer
agreed, the template is approved, the automation is on, and sending is not paused.
"""

import logging
import re
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.communication.models import (
    AutomationRule,
    MessageTemplate,
    WhatsAppChannelState,
    WhatsAppContact,
    WhatsAppMessage,
)
from apps.communication.services.whatsapp import (
    MetaWhatsAppClient,
    normalize_phone_number,
    render_template_placeholders,
)

logger = logging.getLogger(__name__)

STOP_WORDS = {"stop", "stop all", "unsubscribe", "opt out", "optout"}
START_WORDS = {"start", "unstop", "subscribe"}

# Meta error codes (developers.facebook.com, WhatsApp error codes)
RETRYABLE_CODES = {"1", "2", "4", "80007", "130429", "131000", "131016", "131056"}
STOP_ALL_CODES = {  # retrying these makes things worse: a person has to look first
    "10": "Meta permission is missing or was removed",
    "190": "The WhatsApp access token has expired",
    "368": "Meta restricted this WhatsApp account for a policy violation",
    "131005": "Meta permission is missing or was removed",
    "131031": "Meta restricted or disabled this WhatsApp account",
    "131042": "There is a WhatsApp billing problem in Meta",
    "131045": "The WhatsApp number is not registered",
    "133010": "The WhatsApp number is not registered",
}
SPAM_LIMIT_CODE = "131048"  # too many recent messages were blocked or reported


def sending_ready() -> bool:
    return MetaWhatsAppClient().is_configured or settings.WHATSAPP_SIMULATE


def business_name() -> str:
    """The three businesses can share one number, so every message says who it is from."""
    if settings.WHATSAPP_BUSINESS_NAME:
        return settings.WHATSAPP_BUSINESS_NAME
    from apps.common.exports import get_company_export_meta

    return get_company_export_meta()["name"]


def has_opted_out(phone: str) -> bool:
    return WhatsAppContact.objects.filter(
        phone=normalize_phone_number(phone), opted_out_at__isnull=False
    ).exists()


def can_receive(customer) -> bool:
    if not customer or not customer.whatsapp_opt_in or not customer.is_active:
        return False
    phone = normalize_phone_number(customer.phone)
    return 11 <= len(phone) <= 15 and not has_opted_out(phone)


def in_reply_window(phone: str) -> bool:
    """Free text is only allowed within 24 hours of the person's own last message."""
    return WhatsAppContact.objects.filter(
        phone=normalize_phone_number(phone), last_inbound_at__gte=timezone.now() - timedelta(hours=24)
    ).exists()


def template_parameters(body: str, params: dict) -> list[str] | None:
    """Values for {{placeholders}} in order. None when one is missing."""
    values = []
    for name in dict.fromkeys(re.findall(r"{{\s*(\w+)\s*}}", body or "")):
        value = re.sub(r"\s+", " ", str(params.get(name) or "")).strip()  # Meta rejects line breaks
        if not value:
            return None
        values.append(value)
    return values


def queue_automatic_message(
    *, event: str, customer, code: str, reference: str, message_type: str, params: dict, offset_days: int | None = None
) -> dict:
    """Queue one automatic template message. `code` is unique, so each message is sent once only."""
    from apps.communication.tasks import dispatch_whatsapp_message

    if not sending_ready():
        return {"success": False, "reason": "NOT_CONFIGURED"}
    if not can_receive(customer):
        return {"success": False, "reason": "NO_CONSENT_OR_PHONE"}
    if WhatsAppChannelState.current().is_paused:
        return {"success": False, "reason": "PAUSED"}
    rules = AutomationRule.objects.filter(
        trigger_event=event, is_active=True, channel__in=["WhatsApp", "Both"], template__is_active=True
    )
    if offset_days is not None:
        rules = rules.filter(offset_days=offset_days)
    if not settings.WHATSAPP_SIMULATE:
        rules = rules.filter(template__meta_status="APPROVED").exclude(template__meta_template_name="")
    rule = rules.select_related("template").first()
    if not rule:
        return {"success": False, "reason": "NO_APPROVED_RULE"}

    params = {"customer_name": customer.contact_person or customer.name, "business": business_name(), **params}
    if template_parameters(rule.template.body, params) is None:
        logger.warning("WhatsApp message %s skipped: a template value is empty.", code)
        return {"success": False, "reason": "MISSING_VALUE"}
    try:
        with transaction.atomic():
            msg = WhatsAppMessage.objects.create(
                code=code[:40],
                channel="WhatsApp",
                direction="Outbound",
                recipient_name=customer.name,
                recipient_phone=customer.phone,
                customer=customer,
                message_type=message_type,
                trigger_type="Automatic",
                document_reference=reference,
                template=rule.template,
                body=render_template_placeholders(rule.template.body, params),
                metadata={"params": params},
                status="Queued",
            )
    except IntegrityError:
        return {"success": True, "skipped": True}
    AutomationRule.objects.filter(pk=rule.pk).update(runs_count=F("runs_count") + 1, last_run_at=timezone.now())
    transaction.on_commit(lambda: dispatch_whatsapp_message.delay(msg.id))
    return {"success": True, "message_id": msg.id}


def blocked_reason(msg) -> tuple[str, str] | None:
    """Last check just before sending. Returns (code, explanation) when the message must not go out."""
    state = WhatsAppChannelState.current()
    if state.is_paused:
        return "PAUSED", f"WhatsApp sending is paused: {state.reason}"
    if has_opted_out(msg.recipient_phone):
        return "OPTED_OUT", "This person replied STOP."
    if msg.trigger_type == "Automatic" and not can_receive(msg.customer):
        return "NO_CONSENT", "The customer has not agreed to WhatsApp messages."
    if msg.message_type == "Payment reminder" and msg.document_reference:
        from apps.sales.models import SalesInvoice

        if not SalesInvoice.objects.filter(
            code=msg.document_reference, balance_amount__gt=0, status__in=["Pending", "Partial", "Overdue"]
        ).exists():
            return "NOTHING_DUE", "This invoice has no balance due any more."
    if settings.WHATSAPP_SIMULATE:
        return None
    if not MetaWhatsAppClient().is_configured:
        return "NOT_CONFIGURED", "WhatsApp is not connected yet."
    sent_today = WhatsAppMessage.objects.filter(
        channel="WhatsApp", direction="Outbound", dispatched_at__gte=timezone.now() - timedelta(hours=24)
    ).count()
    if sent_today >= settings.WHATSAPP_DAILY_LIMIT:
        return "DAILY_LIMIT", f"The limit of {settings.WHATSAPP_DAILY_LIMIT} messages in 24 hours is reached."
    if msg.template:
        if msg.template.meta_status != "APPROVED" or not msg.template.meta_template_name:
            return "TEMPLATE_NOT_APPROVED", "Meta has not approved this template."
        if template_parameters(msg.template.body, (msg.metadata or {}).get("params", {})) is None:
            return "TEMPLATE_VALUES", "Some details needed by the template are missing."
    elif not in_reply_window(msg.recipient_phone):
        return (
            "OUTSIDE_24H",
            "WhatsApp allows free text only within 24 hours of the customer's last message. Use a template.",
        )
    return None


def handle_error_code(code: str) -> None:
    """Stop all sending when Meta says the number or account is in trouble."""
    code = str(code)
    if code == SPAM_LIMIT_CODE:
        WhatsAppChannelState.pause(
            "Too many people blocked or reported recent messages", until=timezone.now() + timedelta(days=3)
        )
    elif code in STOP_ALL_CODES:
        WhatsAppChannelState.pause(STOP_ALL_CODES[code])
    elif code in ("132015", "132016"):
        logger.error("Meta paused a WhatsApp template for low quality (%s).", code)


def _customers_with_phone(phone: str):
    from apps.parties.models import Customer

    ids = [
        pk
        for pk, raw in Customer.objects.exclude(phone="").values_list("pk", "phone")
        if normalize_phone_number(raw) == phone
    ]
    return Customer.objects.filter(pk__in=ids)


def record_inbound(phone: str, text: str, wamid: str) -> None:
    """Note a reply: opens the 24-hour window and applies STOP / START."""
    phone = normalize_phone_number(phone)
    if not phone or not wamid:
        return
    now = timezone.now()
    contact, _ = WhatsAppContact.objects.get_or_create(phone=phone)
    contact.last_inbound_at = now
    customers = _customers_with_phone(phone)
    word = re.sub(r"[^a-z ]", "", (text or "").lower()).strip()
    if word in STOP_WORDS:
        contact.opted_out_at = now
        customers.update(whatsapp_opt_in=False)
        WhatsAppMessage.objects.filter(
            customer__in=customers, direction="Outbound", status__in=["Queued", "Scheduled"]
        ).update(status="Cancelled", error_code="OPTED_OUT", error_message="This person replied STOP.")
    elif word in START_WORDS and contact.opted_out_at:
        contact.opted_out_at = None
        # Only people who had agreed before; START is not consent for another business on this number
        customers.filter(whatsapp_opt_in_at__isnull=False).update(whatsapp_opt_in=True, whatsapp_opt_in_at=now)
    contact.save()
    # The number is shared, so keep the text only when the sender is this business's customer
    customer = customers.first()
    if customer:
        WhatsAppMessage.objects.get_or_create(
            provider_message_id=wamid,
            defaults={
                "code": f"IN-{wamid[-34:]}",
                "direction": "Inbound",
                "recipient_name": customer.name,
                "recipient_phone": phone,
                "customer": customer,
                "message_type": "Reply",
                "trigger_type": "Customer",
                "body": (text or "[media]")[:4000],
                "status": "Delivered",
                "delivered_at": now,
            },
        )
