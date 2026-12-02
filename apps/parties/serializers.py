"""
Serializers for Customer, Supplier, and Transporter models.
Matches frontend DataTable and form field contracts.
"""

import re

from rest_framework import serializers
from apps.parties.models import Customer, Supplier, Transporter, SupplierBankAccount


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
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]

    code = serializers.CharField(required=False, allow_blank=True)

    def validate_code(self, value):
        if value:
            return value.strip().upper()
        return value

    def create(self, validated_data):
        if not validated_data.get("code"):
            from apps.parties.models import Customer, PartySequence

            validated_data["code"] = PartySequence.next_code("CUST", Customer, digits=4)
        return super().create(validated_data)

    def validate_gstin(self, value):
        if value:
            val = value.strip().upper()
            if len(val) != 15:
                raise serializers.ValidationError(
                    "GSTIN must be exactly 15 characters long."
                )
            return val
        return None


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
        return super().create(validated_data)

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
