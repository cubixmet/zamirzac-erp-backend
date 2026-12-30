"""
Serializers for Customer, Supplier, and Transporter models.
Matches frontend DataTable and form field contracts.
"""

import re
import time

from django.db import OperationalError
from django.utils import timezone
from rest_framework import serializers
from apps.parties.models import (
    Customer,
    CustomerGroup,
    Supplier,
    SupplierBankAccount,
    Transporter,
)


def _create_with_sqlite_retry(create, validated_data):
    """Retry the INSERT when SQLite reports a transient write lock."""
    for attempt in range(8):
        try:
            return create(validated_data)
        except OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 7:
                raise
            time.sleep(0.05 * (attempt + 1))
    return create(validated_data)


class CustomerSerializer(serializers.ModelSerializer):
    """
    Serializes customer entities.
    Maps owner name for display in CRM lists.
    """

    owner_name = serializers.CharField(source="assigned_owner.name", read_only=True)

    class Meta:
        model = Customer
        fields = [
            "id",
            "uuid",
            "code",
            "name",
            "customer_type",
            "customer_group",
            "contact_person",
            "phone",
            "whatsapp_opt_in",
            "whatsapp_opt_in_at",
            "email",
            "address",
            "city",
            "district",
            "state",
            "state_code",
            "gstin",
            "credit_limit",
            "assigned_owner",
            "owner_name",
            "status",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "whatsapp_opt_in_at", "created_at", "updated_at"]

    code = serializers.CharField(required=False, allow_blank=True)

    def validate_code(self, value):
        if value:
            return value.strip().upper()
        return value

    def validate(self, attrs):
        """WhatsApp consent belongs to a phone number, and only the customer can undo a STOP."""
        attrs = super().validate(attrs)
        from apps.communication.services.automation import has_opted_out
        from apps.communication.services.whatsapp import normalize_phone_number

        old = self.instance
        phone = attrs.get("phone", old.phone if old else "")
        phone_changed = bool(old) and normalize_phone_number(phone) != normalize_phone_number(old.phone)
        if phone_changed and "whatsapp_opt_in" not in attrs:
            attrs["whatsapp_opt_in"] = False
        if attrs.get("whatsapp_opt_in") and (phone_changed or not (old and old.whatsapp_opt_in)):
            if not normalize_phone_number(phone):
                raise serializers.ValidationError({"phone": "Enter a phone number for WhatsApp updates."})
            if has_opted_out(phone):
                raise serializers.ValidationError(
                    {"whatsapp_opt_in": "This number replied STOP. The customer must send START to get messages again."}
                )
            attrs["whatsapp_opt_in_at"] = timezone.now()
        return attrs

    def create(self, validated_data):
        if not validated_data.get("code"):
            from apps.parties.models import Customer, PartySequence

            validated_data["code"] = PartySequence.next_code("CUST", Customer, digits=4)
        return _create_with_sqlite_retry(super().create, validated_data)

    def validate_gstin(self, value):
        if value:
            val = value.strip().upper()
            if len(val) != 15:
                raise serializers.ValidationError(
                    "GSTIN must be exactly 15 characters long."
                )
            return val
        return None


class CustomerGroupSerializer(serializers.ModelSerializer):
    """
    Serializes CustomerGroup entities with aggregated member count, sales, and outstanding totals.
    Reads precomputed group metrics from serializer context to avoid N+1 queries.
    """

    customer_count = serializers.SerializerMethodField()
    total_sales = serializers.SerializerMethodField()
    outstanding = serializers.SerializerMethodField()
    customers = serializers.SerializerMethodField()

    class Meta:
        model = CustomerGroup
        fields = [
            "id",
            "uuid",
            "name",
            "price_list",
            "payment_terms",
            "description",
            "is_active",
            "customer_count",
            "total_sales",
            "outstanding",
            "customers",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "customer_count",
            "total_sales",
            "outstanding",
            "customers",
            "created_at",
            "updated_at",
        ]

    def _get_group_stats(self, obj):
        metrics_map = self.context.get("group_metrics_map")
        if metrics_map is not None:
            return metrics_map.get(
                obj.name.strip().lower(),
                {
                    "customer_count": 0,
                    "total_sales": 0.0,
                    "outstanding": 0.0,
                    "customers": [],
                },
            )
        from decimal import Decimal
        from django.db.models import Sum
        from apps.sales.models import SalesInvoice

        custs = list(
            Customer.objects.filter(customer_group__iexact=obj.name, is_active=True)
            .order_by("name")
            .values("id", "code", "name")
        )
        cust_ids = [c["id"] for c in custs]
        if not cust_ids:
            return {
                "customer_count": 0,
                "total_sales": 0.0,
                "outstanding": 0.0,
                "customers": [],
            }
        non_gst = bool(self.context.get("non_gst_mode", False))
        agg = (
            SalesInvoice.objects.filter(customer_id__in=cust_ids, is_non_gst=non_gst)
            .exclude(status="Cancelled")
            .aggregate(
                total_sales=Sum("total_amount"),
                outstanding=Sum("balance_amount"),
            )
        )
        return {
            "customer_count": len(custs),
            "total_sales": float(agg["total_sales"] or Decimal("0.00")),
            "outstanding": float(agg["outstanding"] or Decimal("0.00")),
            "customers": custs,
        }

    def get_customer_count(self, obj):
        return self._get_group_stats(obj)["customer_count"]

    def get_total_sales(self, obj):
        return self._get_group_stats(obj)["total_sales"]

    def get_outstanding(self, obj):
        return self._get_group_stats(obj)["outstanding"]

    def get_customers(self, obj):
        return self._get_group_stats(obj)["customers"]

    def validate_name(self, value):
        cleaned = (value or "").strip()
        if not cleaned:
            raise serializers.ValidationError("Group name is required.")
        qs = CustomerGroup.objects.filter(name__iexact=cleaned)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                f"A customer group named '{cleaned}' already exists."
            )
        return cleaned

    def validate_price_list(self, value):
        cleaned = (value or "").strip()
        return cleaned or "Standard"

    def update(self, instance, validated_data):
        from django.db import transaction

        old_name = instance.name
        with transaction.atomic():
            updated = super().update(instance, validated_data)
            if updated.name != old_name:
                Customer.objects.filter(customer_group__iexact=old_name).update(
                    customer_group=updated.name
                )
        return updated


class SupplierSerializer(serializers.ModelSerializer):
    """
    Serializes supplier / vendor entities.
    """

    class Meta:
        model = Supplier
        fields = [
            "id",
            "uuid",
            "code",
            "name",
            "category",
            "contact_person",
            "phone",
            "email",
            "address",
            "city",
            "state",
            "state_code",
            "gstin",
            "payment_terms",
            "rating",
            "status",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]

    code = serializers.CharField(required=False, allow_blank=True)

    def validate_code(self, value):
        if value:
            return value.strip().upper()
        return value

    def create(self, validated_data):
        if not validated_data.get("code"):
            from apps.parties.models import PartySequence, Supplier

            validated_data["code"] = PartySequence.next_code("SUP", Supplier, digits=3)
        return _create_with_sqlite_retry(super().create, validated_data)

    def validate_gstin(self, value):
        if value:
            val = value.strip().upper()
            if len(val) != 15:
                raise serializers.ValidationError(
                    "GSTIN must be exactly 15 characters long."
                )
            return val
        return None


class TransporterSerializer(serializers.ModelSerializer):
    """
    Serializes transporters and freight agencies.
    """

    class Meta:
        model = Transporter
        fields = [
            "id",
            "uuid",
            "code",
            "name",
            "contact_person",
            "phone",
            "gstin",
            "vehicle_types",
            "status",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]

    def validate_code(self, value):
        return value.strip().upper()


class MaskedAccountNumberField(serializers.CharField):
    """
    Serializes bank account numbers with standard masking (•••• •••• {last4}).
    Accepts raw unmasked account numbers on input (create/update), but always
    outputs the masked representation on serialization.
    """

    def to_representation(self, value):
        if not value or len(value) < 4:
            return "•••• ••••"
        return f"•••• •••• {value[-4:]}"


_MASKED_ACCOUNT_RE = re.compile(r"(?:[•·*]|^[xX]{3,})")


def reject_masked_account_number(
    value: str | None, current_value: str | None = None
) -> str | None:
    """
    Reject masked or placeholder bank account strings on write so a client
    never overwrites a real stored account number with a masked display string.
    """
    if value is None:
        return value
    cleaned = str(value).strip()
    if not cleaned:
        return cleaned
    masked_current = (
        MaskedAccountNumberField().to_representation(current_value)
        if current_value is not None
        else None
    )
    if _MASKED_ACCOUNT_RE.search(cleaned) or cleaned in ("•••• ••••", masked_current):
        raise serializers.ValidationError(
            "Masked account numbers cannot be submitted. Enter the full account number or omit the field to keep it unchanged."
        )
    return cleaned


class SupplierBankAccountSerializer(serializers.ModelSerializer):
    """
    Serializes SupplierBankAccount entities.
    Enforces server-side masking on output.
    Protects verification fields from self-assertion by clients.
    """

    account_number = MaskedAccountNumberField(max_length=50)
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    supplier_code = serializers.CharField(source="supplier.code", read_only=True)
    verified_by_name = serializers.CharField(
        source="verified_by.name", read_only=True
    )

    class Meta:
        model = SupplierBankAccount
        fields = [
            "id",
            "uuid",
            "supplier",
            "supplier_code",
            "supplier_name",
            "beneficiary_name",
            "account_number",
            "ifsc_code",
            "bank_name",
            "branch_name",
            "account_type",
            "is_primary",
            "verification_status",
            "verification_method",
            "verified_at",
            "verified_by",
            "verified_by_name",
            "rejection_reason",
            "duplicate_detected",
            "compliance_notes",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "supplier_code",
            "supplier_name",
            "verification_status",
            "verification_method",
            "verified_at",
            "verified_by",
            "verified_by_name",
            "rejection_reason",
            "duplicate_detected",
            "created_at",
            "updated_at",
        ]

    def validate_ifsc_code(self, value):
        from apps.parties.validators import validate_ifsc_code

        return validate_ifsc_code(value)

    def validate_account_number(self, value):
        from apps.parties.validators import validate_account_number

        return validate_account_number(value)

    def validate_beneficiary_name(self, value):
        from apps.parties.validators import sanitize_beneficiary_name

        return sanitize_beneficiary_name(value)

    def validate(self, attrs):
        instance = getattr(self, "instance", None)
        supplier = attrs.get("supplier", getattr(instance, "supplier", None))
        is_primary = attrs.get("is_primary", getattr(instance, "is_primary", False))
        is_active = attrs.get("is_active", getattr(instance, "is_active", True))

        # Disallow reassignment of supplier on updates
        if instance and "supplier" in attrs and attrs["supplier"] != instance.supplier:
            raise serializers.ValidationError(
                {
                    "supplier": "Reassigning a bank account to a different supplier is prohibited."
                }
            )

        if is_primary and is_active and supplier:
            existing_primaries = SupplierBankAccount.objects.filter(
                supplier=supplier, is_primary=True, is_active=True
            )
            if instance:
                existing_primaries = existing_primaries.exclude(id=instance.id)
            if existing_primaries.exists():
                raise serializers.ValidationError(
                    {
                        "is_primary": "Another active primary account already exists for this supplier. "
                        "Use the set-primary endpoint to change the primary account safely."
                    }
                )

        return attrs
