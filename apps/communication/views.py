"""
API Views and Webhook Receivers for Communication & WhatsApp Automation.
Adheres strictly to AI_DEVELOPMENT_RULES.md:
- Meta Webhook challenge verification (GET) and HMAC-SHA256 signature verification (POST).
- Fast acknowledgement (<200ms) with asynchronous status updates.
- DRF ViewSets with standard pagination, searching, sorting, and RBAC permissions.
"""

import hashlib
import hmac
import json
import logging
import os
import uuid
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db.models import Count, Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.permissions import HasERPModulePermission
from apps.communication.models import (
    AutomationRule,
    MessageTemplate,
    WebhookEventLog,
    WhatsAppChannelState,
    WhatsAppMessage,
)
from apps.communication.serializers import (
    WhatsAppMessageSerializer,
    MessageTemplateSerializer,
    AutomationRuleSerializer,
)
from apps.communication.services.automation import blocked_reason, handle_error_code, record_inbound
from apps.communication.services.whatsapp import MetaWhatsAppClient
from apps.communication.tasks import dispatch_whatsapp_message, forward_whatsapp_webhook

logger = logging.getLogger(__name__)


class WhatsAppWebhookView(APIView):
    """
    Inbound Webhook Controller for Meta WhatsApp Business Platform.
    Handles verification handshake (GET) and real-time status callbacks (POST).
    """

    permission_classes = [AllowAny]

    def get(self, request):
        """
        Meta Webhook verification challenge.
        Checks hub.mode == 'subscribe' and matches hub.verify_token.
        """
        mode = request.GET.get("hub.mode")
        token = request.GET.get("hub.verify_token")
        challenge = request.GET.get("hub.challenge")

        configured_token = (os.environ.get("WHATSAPP_WEBHOOK_VERIFY_TOKEN") or "").strip()

        if (
            mode == "subscribe"
            and configured_token
            and token is not None
            and hmac.compare_digest(token.encode("utf-8"), configured_token.encode("utf-8"))
        ):
            logger.info("Meta WhatsApp Webhook subscription verified successfully.")
            return HttpResponse(challenge or "", content_type="text/plain", status=200)

        logger.warning("Meta WhatsApp Webhook verification failed.")
        return HttpResponse("Verification token mismatch", status=403)

    def post(self, request):
        """
        Inbound webhook status updates (sent, delivered, read, failed).
        Verifies X-Hub-Signature-256 header and updates WhatsAppMessage records.
        """
        raw_body = request.body
        app_secret = (os.environ.get("WHATSAPP_APP_SECRET") or "").strip()
        if not app_secret and not settings.WHATSAPP_SIMULATE:
            return HttpResponse("WhatsApp is not connected", status=403)

        # Validate HMAC signature over raw request body bytes whenever app secret is configured
        if app_secret:
            expected_sig = (request.headers.get("X-Hub-Signature-256") or "").strip()
            if not expected_sig.startswith("sha256="):
                logger.warning("Webhook HMAC signature header missing or malformed.")
                return HttpResponse("Missing or invalid signature", status=401)
            computed = b"sha256=" + hmac.new(
                app_secret.encode("utf-8"), raw_body, hashlib.sha256
            ).hexdigest().encode("ascii")
            if not hmac.compare_digest(expected_sig.encode("utf-8"), computed):
                logger.warning("Webhook HMAC signature validation failed.")
                return HttpResponse("Invalid signature", status=401)

        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception:
            return HttpResponse("Malformed JSON", status=400)

        # Log webhook compactly & idempotently to prevent duplicate storage bloat
        body_hash = hashlib.sha256(raw_body or b"{}").hexdigest()[:24]
        event_id = f"wh_{body_hash}"
        compact_summary = {
            "entries": len(payload.get("entry", []) or []),
            "statuses": [
                {
                    "id": s.get("id"),
                    "status": s.get("status"),
                    "timestamp": s.get("timestamp"),
                }
                for e in (payload.get("entry", []) or [])
                for c in (e.get("changes", []) or [])
                for s in ((c.get("value", {}) or {}).get("statuses", []) or [])
            ][:20],
        }
        is_new = True
        try:
            _, is_new = WebhookEventLog.objects.get_or_create(
                event_id=event_id,
                defaults={
                    "event_type": "meta_whatsapp_status",
                    "payload": compact_summary,
                    "processed": True,
                },
            )
        except Exception:
            pass

        if not is_new:
            return HttpResponse("EVENT_RECEIVED", status=200)  # Meta repeats events

        for url in settings.WHATSAPP_WEBHOOK_FORWARD_URLS:
            try:
                forward_whatsapp_webhook.delay(
                    url, raw_body.decode("utf-8"), request.headers.get("X-Hub-Signature-256", "")
                )
            except Exception:
                logger.exception("WhatsApp event could not be passed on.")

        try:
            for entry in payload.get("entry", []) or []:
                for change in entry.get("changes", []) or []:
                    self._process_change(change.get("field"), change.get("value") or {})
        except Exception as exc:
            logger.exception("Error processing webhook payload (%s).", type(exc).__name__)

        # Return fast 200 OK to Meta
        return HttpResponse("EVENT_RECEIVED", status=200)

    # A late "delivered" must not overwrite "read"
    EARLIER_STATUSES = {
        "Sent": ["Queued", "Sending"],
        "Delivered": ["Queued", "Sending", "Sent", "Failed"],
        "Read": ["Queued", "Sending", "Sent", "Failed", "Delivered"],
        "Failed": ["Queued", "Sending", "Sent"],
    }

    def _process_change(self, field, value):
        for stat in value.get("statuses", []) or []:
            new_status = str(stat.get("status") or "").capitalize()  # sent, delivered, read, failed
            wamid = stat.get("id")
            if new_status not in self.EARLIER_STATUSES or not wamid:
                continue
            changes: dict[str, Any] = {"status": new_status}
            if new_status == "Delivered":
                changes["delivered_at"] = timezone.now()
            elif new_status == "Read":
                changes["read_at"] = timezone.now()
            elif new_status == "Failed":
                error = (stat.get("errors") or [{}])[0]
                changes["error_code"] = str(error.get("code", "META_ERROR"))
                changes["error_message"] = error.get("title") or "Delivery failed"
                handle_error_code(changes["error_code"])
            WhatsAppMessage.objects.filter(
                provider_message_id=wamid, direction="Outbound", status__in=self.EARLIER_STATUSES[new_status]
            ).update(**changes)

        for item in value.get("messages", []) or []:
            interactive = item.get("interactive") or {}
            text = (
                (item.get("text") or {}).get("body")
                or (item.get("button") or {}).get("text")
                or (interactive.get("button_reply") or interactive.get("list_reply") or {}).get("title")
                or ""
            )
            record_inbound(item.get("from", ""), text, item.get("id", ""))

        if field == "account_update" and value.get("event") in (
            "ACCOUNT_RESTRICTION",
            "ACCOUNT_VIOLATION",
            "DISABLED_UPDATE",
        ):
            WhatsAppChannelState.pause("Meta reported a policy problem with this WhatsApp account")
        elif field == "phone_number_quality_update" and value.get("event") == "FLAGGED":
            WhatsAppChannelState.pause("Meta flagged the number for low quality")


class WhatsAppMessageViewSet(viewsets.ModelViewSet):
    """
    CRUD and actions for WhatsApp and Communication Message Log.
    """

    queryset = WhatsAppMessage.objects.select_related("template", "customer").all()
    serializer_class = WhatsAppMessageSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Automation"
    action_permissions_map = {
        "retry_message": "Edit",
        "cancel_message": "Edit",
        "compose_message": "Create",
    }

    def get_queryset(self):
        qs = super().get_queryset()
        status_param = self.request.query_params.get("status")
        channel = self.request.query_params.get("channel")
        msg_type = self.request.query_params.get("type")
        q = self.request.query_params.get("q")

        if status_param:
            qs = qs.filter(status=status_param)
        if channel:
            qs = qs.filter(channel=channel)
        if msg_type:
            qs = qs.filter(message_type=msg_type)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(recipient_name__icontains=q)
                | Q(recipient_phone__icontains=q)
                | Q(document_reference__icontains=q)
            )
        return qs

    @action(detail=True, methods=["post"], url_path="retry")
    def retry_message(self, request, pk=None):
        """Retries a failed or scheduled message."""
        msg = self.get_object()
        if msg.direction != "Outbound" or msg.status not in ["Failed", "Cancelled", "Scheduled"]:
            return Response(
                {"success": False, "message": f"A message with status {msg.status} cannot be sent again."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        blocked = blocked_reason(msg)
        if blocked:
            return Response({"success": False, "message": blocked[1]}, status=status.HTTP_400_BAD_REQUEST)
        msg.status = "Queued"
        msg.error_code = ""
        msg.error_message = ""
        msg.save(update_fields=["status", "error_code", "error_message"])
        dispatch_whatsapp_message.delay(msg.id)
        return Response({"success": True, "message": f"Message {msg.code} queued for retry."})

    @action(detail=True, methods=["post"], url_path="cancel")
    def cancel_message(self, request, pk=None):
        """Cancels a scheduled or queued message."""
        msg = self.get_object()
        if msg.status in ["Delivered", "Read", "Sent"]:
            return Response(
                {"success": False, "message": f"Cannot cancel an already dispatched message ({msg.status})."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        msg.status = "Cancelled"
        msg.save(update_fields=["status"])
        return Response({"success": True, "message": f"Message {msg.code} cancelled."})

    @action(detail=False, methods=["post"], url_path="compose")
    def compose_message(self, request):
        """Manually creates and dispatches a new WhatsApp message."""
        data = request.data
        to_phone = data.get("phone", "")
        recipient_name = data.get("recipient_name", "Customer")
        body = data.get("body", "")
        template_id = data.get("template_id")
        channel = data.get("channel", "WhatsApp")

        if not to_phone or not body:
            return Response(
                {"success": False, "message": "Phone number and message body are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        code = f"MSG-{uuid.uuid4().hex[:8].upper()}"
        template = MessageTemplate.objects.filter(pk=template_id).first() if template_id else None

        msg = WhatsAppMessage(
            code=code,
            channel=channel,
            direction="Outbound",
            recipient_name=recipient_name,
            recipient_phone=to_phone,
            message_type="Manual",
            trigger_type="Manual",
            template=template,
            body=body,
            metadata={"params": data.get("params") or {}},
            status="Queued",
        )
        if channel != "WhatsApp":
            blocked = ("WRONG_CHANNEL", "Emails cannot be sent from this screen.")
        else:
            blocked = blocked_reason(msg)
        if blocked:
            return Response({"success": False, "message": blocked[1]}, status=status.HTTP_400_BAD_REQUEST)
        msg.save()
        try:
            dispatch_whatsapp_message.delay(msg.id)
        except Exception:
            # Fallback: run synchronously if Celery broker is not available (dev/simulation mode)
            dispatch_whatsapp_message.apply(args=[msg.id])
        return Response(
            {"success": True, "message": f"Message {code} queued for dispatch to {to_phone}.", "data": WhatsAppMessageSerializer(msg).data},
            status=status.HTTP_201_CREATED,
        )


class MessageTemplateViewSet(viewsets.ModelViewSet):
    """
    CRUD for Reusable Message Templates.
    """

    queryset = MessageTemplate.objects.all()
    serializer_class = MessageTemplateSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Automation"


class AutomationRuleViewSet(viewsets.ModelViewSet):
    """
    CRUD for Automation Rules with toggle action.
    """

    queryset = AutomationRule.objects.select_related("template").all()
    serializer_class = AutomationRuleSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Automation"
    action_permissions_map = {"toggle_rule": "Edit"}

    @action(detail=True, methods=["post"], url_path="toggle")
    def toggle_rule(self, request, pk=None):
        rule = self.get_object()
        rule.is_active = not rule.is_active
        rule.save(update_fields=["is_active"])
        return Response({"success": True, "is_active": rule.is_active, "name": rule.name})


class WhatsAppStatusView(APIView):
    """Whether WhatsApp is connected or paused. POST {"action": "pause" | "resume"} changes it."""

    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Automation"

    def get(self, request):
        from apps.parties.models import Customer

        state = WhatsAppChannelState.current()
        return Response(
            {
                "connected": MetaWhatsAppClient().is_configured,
                "paused": state.is_paused,
                "paused_until": state.paused_until if state.is_paused else None,
                "reason": state.reason if state.is_paused else "",
                "daily_limit": settings.WHATSAPP_DAILY_LIMIT,
                "sent_last_24h": WhatsAppMessage.objects.filter(
                    channel="WhatsApp",
                    direction="Outbound",
                    dispatched_at__gte=timezone.now() - timedelta(hours=24),
                ).count(),
                "customers_agreed": Customer.objects.filter(whatsapp_opt_in=True).count(),
                "templates": list(
                    MessageTemplate.objects.exclude(meta_template_name="").values("name", "meta_status")
                ),
            }
        )

    def post(self, request):
        wanted = request.data.get("action")
        if wanted == "resume":
            WhatsAppChannelState.resume()
        elif wanted == "pause":
            WhatsAppChannelState.pause(f"Paused by {request.user}")
        else:
            return Response({"message": "Use pause or resume."}, status=status.HTTP_400_BAD_REQUEST)
        return self.get(request)


class CommunicationStatsView(APIView):
    """
    Returns aggregated KPI counters and 10-day chart metrics for Communication Dashboard.
    """

    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Automation"

    def get(self, request):
        now = timezone.now()
        ten_days_ago = now - timedelta(days=10)

        # Status KPIs
        status_counts = WhatsAppMessage.objects.values("status").annotate(count=Count("id"))
        stats = {s["status"]: s["count"] for s in status_counts}

        scheduled_cnt = stats.get("Scheduled", 0) + stats.get("Queued", 0)
        sent_delivered_cnt = stats.get("Sent", 0) + stats.get("Delivered", 0) + stats.get("Read", 0)
        failed_cnt = stats.get("Failed", 0)
        cancelled_cnt = stats.get("Cancelled", 0)

        # Active automations
        total_rules = AutomationRule.objects.count()
        active_rules = AutomationRule.objects.filter(is_active=True).count()

        # Last 10 days chart
        daily_records = (
            WhatsAppMessage.objects.filter(created_at__gte=ten_days_ago)
            .values("created_at__date", "channel")
            .annotate(cnt=Count("id"))
        )

        chart_map = {}
        for d in range(10):
            day_dt = (ten_days_ago + timedelta(days=d)).date()
            day_str = day_dt.strftime("%Y-%m-%d")
            chart_map[day_str] = {"d": day_str[8:], "WhatsApp": 0, "Email": 0}

        for r in daily_records:
            d_key = r["created_at__date"].strftime("%Y-%m-%d")
            if d_key in chart_map:
                ch = r["channel"]
                if ch in ["WhatsApp", "Email"]:
                    chart_map[d_key][ch] += r["cnt"]

        chart = sorted(chart_map.values(), key=lambda x: x["d"])

        return Response({
            "kpis": {
                "scheduled": scheduled_cnt,
                "sent_delivered": sent_delivered_cnt,
                "failed": failed_cnt,
                "cancelled": cancelled_cnt,
                "active_automations": f"{active_rules}/{total_rules}",
            },
            "chart": chart,
        })
