"""
Meta WhatsApp Business Cloud API integration service.
Adheres strictly to AI_DEVELOPMENT_RULES.md:
- E.164 phone number normalization (defaulting to Indian +91).
- Non-blocking, robust error handling with graceful fallback to simulation mode when unconfigured.
- Supports both Template and Text messaging formats.
"""

import json
import logging
import os
import re
import urllib.error
import urllib.request
import uuid
from decimal import Decimal
from typing import Any, Optional
from django.conf import settings
from apps.core.models import AuditLog

logger = logging.getLogger(__name__)


def normalize_phone_number(raw_phone: str) -> str:
    """
    Normalizes a phone number to standard E.164 without leading plus.
    Defaults standard 10-digit Indian numbers to '91' country code prefix.
    """
    if not raw_phone:
        return ""
    digits = re.sub(r"\D", "", raw_phone)
    if len(digits) == 10:
        return f"91{digits}"
    if len(digits) == 11 and digits.startswith("0"):
        return f"91{digits[1:]}"
    if len(digits) == 12 and digits.startswith("91"):
        return digits
    return digits


def render_template_placeholders(template_body: str, context: dict) -> str:
    """
    Replaces named placeholder tokens like {{customer_name}}, {{amount}},
    {{invoice_number}}, {{due_date}} with actual transaction values.
    """
    rendered = template_body or ""
    for key, value in context.items():
        placeholder = f"{{{{{key}}}}}"
        rendered = rendered.replace(placeholder, str(value or ""))
    return rendered


class MetaWhatsAppClient:
    """
    Client for Meta WhatsApp Business Platform Cloud API.
    """

    def __init__(self):
        self.api_token = os.environ.get("WHATSAPP_API_TOKEN") or os.environ.get("WHATSAPP_TOKEN") or ""
        self.phone_number_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID") or ""
        self.is_configured = bool(self.api_token and self.phone_number_id)

    def send_message(
        self,
        to_phone: str,
        body: str,
        template_name: Optional[str] = None,
        language_code: str = "en_US",
        components: Optional[list] = None,
        request_user=None,
    ) -> dict:
        """
        Sends an outbound WhatsApp message.
        If credentials are not configured in environment, gracefully dispatches in
        Simulation Mode and logs the transaction.
        """
        clean_phone = normalize_phone_number(to_phone)
        if not clean_phone or len(clean_phone) < 10:
            return {
                "success": False,
                "error_code": "INVALID_PHONE",
                "message": f"Invalid recipient phone number: '{to_phone}'.",
                "simulated": not self.is_configured,
            }

        if not self.is_configured and not settings.WHATSAPP_SIMULATE:
            return {
                "success": False,
                "error_code": "NOT_CONFIGURED",
                "message": "WhatsApp is not connected yet.",
                "simulated": False,
            }

        if not self.is_configured:
            # Safe Development / Simulation Mode
            simulated_wamid = f"wamid.SIMULATED_{uuid.uuid4().hex[:18]}"
            logger.info(
                "WhatsApp Cloud API credentials unconfigured in .env. Simulating dispatch to %s (ID: %s)",
                clean_phone,
                simulated_wamid,
            )
            try:
                AuditLog.objects.create(
                    user=request_user if getattr(request_user, "is_authenticated", False) else None,
                    user_name=getattr(request_user, "name", str(request_user)) if request_user else "System",
                    action="WhatsApp Message Simulated",
                    module="Communication",
                    record=clean_phone,
                    description=f"Simulated WhatsApp message to {clean_phone}. Message ID: {simulated_wamid}",
                )
            except Exception:
                pass
            return {
                "success": True,
                "message_id": simulated_wamid,
                "status": "sent",
                "simulated": True,
                "message": f"Message dispatched in Simulation Mode (Credentials not set in .env).",
            }

        # Real Meta Cloud API Dispatch
        url = f"https://graph.facebook.com/{settings.WHATSAPP_GRAPH_VERSION}/{self.phone_number_id}/messages"
        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }

        if template_name:
            payload: dict[str, Any] = {
                "messaging_product": "whatsapp",
                "to": clean_phone,
                "type": "template",
                "template": {
                    "name": template_name,
                    "language": {"code": language_code},
                },
            }
            if components:
                payload["template"]["components"] = components
        else:
            payload = {
                "messaging_product": "whatsapp",
                "to": clean_phone,
                "type": "text",
                "text": {"body": body},
            }

        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp_body = resp.read().decode("utf-8")
                res_data = json.loads(resp_body) if resp_body else {}
                msg_id = res_data.get("messages", [{}])[0].get("id", f"wamid.{uuid.uuid4().hex[:16]}")

                try:
                    AuditLog.objects.create(
                        user=request_user if getattr(request_user, "is_authenticated", False) else None,
                        user_name=getattr(request_user, "name", str(request_user)) if request_user else "System",
                        action="WhatsApp Message Dispatched",
                        module="Communication",
                        record=clean_phone,
                        description=f"WhatsApp message dispatched via Meta Cloud API. Message ID: {msg_id}",
                    )
                except Exception:
                    pass

                return {
                    "success": True,
                    "message_id": msg_id,
                    "status": "sent",
                    "simulated": False,
                    "message": "Message successfully dispatched via Meta Cloud API.",
                }
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8") if err.fp else ""
            error_code = "HTTP_ERROR"
            try:
                err_json = json.loads(err_body)
                err_detail = err_json.get("error", {})
                error_msg = err_detail.get("message", err.reason)
                error_code = str(err_detail.get("code", err.code))
            except Exception:
                error_msg = err.reason or str(err)
            logger.warning("Meta WhatsApp Cloud API error: %s (%s)", error_msg, error_code)
            return {
                "success": False,
                "error_code": error_code,
                "message": f"Meta API Error ({error_code}): {error_msg}",
                "simulated": False,
            }
        except urllib.error.URLError as exc:
            logger.error("Meta WhatsApp Cloud API network timeout or connection error: %s", exc)
            return {
                "success": False,
                "error_code": "CONNECTION_TIMEOUT",
                "message": f"Network error contacting Meta API: {str(exc.reason)}",
                "simulated": False,
            }
