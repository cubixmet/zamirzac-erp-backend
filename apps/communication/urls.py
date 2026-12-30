"""
URL routes for Communication & WhatsApp Automation module.
"""

from django.urls import include, path
from rest_framework.routers import DefaultRouter
from apps.communication.views import (
    WhatsAppMessageViewSet,
    MessageTemplateViewSet,
    AutomationRuleViewSet,
    WhatsAppWebhookView,
    CommunicationStatsView,
    WhatsAppStatusView,
)

router = DefaultRouter()
router.register(r"messages", WhatsAppMessageViewSet, basename="whatsapp-message")
router.register(r"templates", MessageTemplateViewSet, basename="message-template")
router.register(r"rules", AutomationRuleViewSet, basename="automation-rule")

urlpatterns = [
    # Public Meta WhatsApp Webhook endpoint (GET for challenge, POST for events)
    path("webhook/", WhatsAppWebhookView.as_view(), name="whatsapp_webhook"),
    # Dashboard summary statistics
    path("stats/", CommunicationStatsView.as_view(), name="communication_stats"),
    path("whatsapp-status/", WhatsAppStatusView.as_view(), name="whatsapp_status"),
    # Standard ViewSet routes
    path("", include(router.urls)),
]
