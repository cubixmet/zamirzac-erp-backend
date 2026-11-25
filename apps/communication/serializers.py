"""
Serializers for Communication and WhatsApp Automation module.
"""

from rest_framework import serializers
from apps.communication.models import WhatsAppMessage, MessageTemplate, AutomationRule


class MessageTemplateSerializer(serializers.ModelSerializer):
    class Meta:
        model = MessageTemplate
        fields = "__all__"


class AutomationRuleSerializer(serializers.ModelSerializer):
    template_name = serializers.ReadOnlyField(source="template.name")

    class Meta:
        model = AutomationRule
        fields = "__all__"


class WhatsAppMessageSerializer(serializers.ModelSerializer):
    template_name = serializers.ReadOnlyField(source="template.name")

    class Meta:
        model = WhatsAppMessage
        fields = "__all__"
