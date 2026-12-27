"""
Serializers for authentication, users, roles, branches, and company configuration.
Conforms strictly to frontend contracts in src/data/admin.ts and src/lib/access.tsx.
"""

import os
import uuid
from rest_framework import serializers
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenRefreshSerializer
from rest_framework_simplejwt.tokens import RefreshToken
from apps.core.models import AuditLog, Branch, Company, Notification, Role, SystemSetting, User
from apps.core.non_gst import (
    issue_tokens_for_user,
    strip_non_gst_password_prefix,
    token_has_non_gst_mode,
)


class RoleSerializer(serializers.ModelSerializer):
    """Serializes the RBAC Role entity and its 16x6 permission matrix."""

    class Meta:
        model = Role
        fields = [
            "id",
            "name",
            "description",
            "is_system",
            "matrix",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_matrix(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("Permission matrix must be a JSON object.")
        return value


class BranchSerializer(serializers.ModelSerializer):
    """Serializes configurable physical branch locations."""

    code = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = Branch
        fields = [
            "id",
            "code",
            "name",
            "branch_type",
            "address",
            "city",
            "state",
            "state_code",
            "gstin",
            "is_active",
            "latitude",
            "longitude",
            "geofence_radius_meters",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_code(self, value):
        """Ensure branch codes are uppercase without spaces and unique."""
        code = value.strip().upper()
        instance = getattr(self, "instance", None)
        query = Branch.objects.filter(code=code)
        if instance:
            query = query.exclude(pk=instance.pk)
        if code and query.exists():
            raise serializers.ValidationError(f"Branch code '{code}' already exists.")
        return code

    def create(self, validated_data):
        code = validated_data.get("code")
        if not code:
            name = validated_data.get("name", "BRANCH")
            code = "".join(c for c in name.upper() if c.isalnum() or c in "-_")[:8] or "BR"
        base_code = code
        counter = 1
        while Branch.objects.filter(code=code).exists():
            code = f"{base_code[:6]}-{counter}"
            counter += 1
        validated_data["code"] = code
        return super().create(validated_data)


class UserProfileUpdateSerializer(serializers.ModelSerializer):
    """Validates self-service profile updates via /api/v1/auth/me/."""

    name = serializers.CharField(max_length=150, min_length=1)
    phone = serializers.CharField(max_length=25, required=False, allow_blank=True)
    department = serializers.CharField(max_length=100, required=False, allow_blank=True)

    class Meta:
        model = User
        fields = ["name", "phone", "department"]


class UserSerializer(serializers.ModelSerializer):
    """
    Serializes user accounts, nesting role and branch summaries
    to match frontend AppUser interface.
    """

    role_name = serializers.CharField(source="role.name", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    matrix = serializers.JSONField(source="role.matrix", read_only=True)

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "name",
            "phone",
            "department",
            "role",
            "role_name",
            "matrix",
            "branch",
            "branch_name",
            "status",
            "is_staff",
            "is_superuser",
            "is_active",
            "two_factor_enabled",
            "last_login",
            "created_at",
        ]
        read_only_fields = ["id", "is_superuser", "last_login", "created_at"]

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        role_val = data.get("role")
        if role_val is not None and role_val != "" and not str(role_val).isdigit():
            role_obj = Role.objects.filter(name__iexact=str(role_val)).first()
            if role_obj:
                data["role"] = role_obj.pk
            else:
                raise serializers.ValidationError({"role": f"Role '{role_val}' does not exist."})
        return super().to_internal_value(data)


class UserCreateSerializer(serializers.ModelSerializer):
    """Serializer for provisioning new user accounts with password hashing."""

    password = serializers.CharField(write_only=True, required=False, min_length=8)

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "name",
            "phone",
            "department",
            "role",
            "branch",
            "password",
            "status",
        ]

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        role_val = data.get("role")
        if role_val is not None and role_val != "" and not str(role_val).isdigit():
            role_obj = Role.objects.filter(name__iexact=str(role_val)).first()
            if role_obj:
                data["role"] = role_obj.pk
            else:
                raise serializers.ValidationError({"role": f"Role '{role_val}' does not exist."})
        return super().to_internal_value(data)

    def create(self, validated_data):
        # No password given: the account stays unusable until one is set (the view generates it)
        password = validated_data.pop("password", None) or None
        user = User.objects.create_user(password=password, **validated_data)
        return user


def build_auth_user_payload(user, *, non_gst_mode: bool = False) -> dict:
    """Shared login / mode-switch user payload for the frontend AuthUser contract."""
    # Superusers without an assigned role get full Administrator access automatically.
    superuser_matrix = {
        mod: {
            "View": True,
            "Create": True,
            "Edit": True,
            "Delete": True,
            "Export": True,
            "Approve": True,
        }
        for mod in [
            "Accounting",
            "GST",
            "Sales",
            "Quotations",
            "CRM",
            "Purchase",
            "Inventory",
            "Manufacturing",
            "Employees",
            "Attendance",
            "Payroll",
            "Travel",
            "Automation",
            "Reports",
            "Settings",
            "Documents",
        ]
    }

    if user.is_superuser and not user.role:
        admin_role = Role.objects.filter(name="Administrator").first()
        if admin_role:
            role_name = admin_role.name
            role_id = admin_role.id
            matrix = admin_role.matrix
        else:
            role_name = "Administrator"
            role_id = 1
            matrix = superuser_matrix
    else:
        role_name = user.role.name if user.role else "No Role"
        role_id = user.role.id if user.role else None
        matrix = user.role.matrix if user.role else {}

    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "phone": user.phone,
        "department": user.department,
        "role": role_name,
        "role_id": role_id,
        "matrix": matrix,
        "branch": user.branch.name if user.branch else None,
        "branch_id": user.branch.id if user.branch else None,
        "is_staff": user.is_staff,
        "is_superuser": user.is_superuser,
        "non_gst_mode": bool(non_gst_mode) and bool(user.is_superuser),
    }


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    """
    Extends standard JWT token serializer to return user identity,
    role name, and full 16x6 permission matrix in the login response.

    Superusers may prefix their password with **** to enter Non-GST Mode.
    Non-superusers using the prefix receive a generic auth failure.
    """

    def validate(self, attrs):
        raw_password = attrs.get("password", "")
        real_password, wants_non_gst = strip_non_gst_password_prefix(raw_password)
        attrs = {**attrs, "password": real_password}

        data = super().validate(attrs)
        user = self.user

        if wants_non_gst and not user.is_superuser:
            # Do not reveal that Non-GST Mode exists to non-superusers.
            raise serializers.ValidationError(
                {"detail": "No active account found with the given credentials."}
            )

        non_gst_mode = bool(wants_non_gst and user.is_superuser)
        tokens = issue_tokens_for_user(user, non_gst_mode=non_gst_mode)
        data["refresh"] = tokens["refresh"]
        data["access"] = tokens["access"]
        data["user"] = build_auth_user_payload(user, non_gst_mode=non_gst_mode)
        return data


class CustomTokenRefreshSerializer(TokenRefreshSerializer):
    """Preserve non_gst_mode across access/refresh rotation."""

    def validate(self, attrs):
        incoming = RefreshToken(attrs["refresh"])
        non_gst_mode = token_has_non_gst_mode(incoming)
        data = super().validate(attrs)

        user_id = incoming.get("user_id")
        user = User.objects.filter(pk=user_id, is_active=True).first()
        if user is None:
            raise serializers.ValidationError({"detail": "Token is invalid or expired."})

        # Only superusers may retain Non-GST Mode after refresh.
        non_gst_mode = bool(non_gst_mode and user.is_superuser)
        tokens = issue_tokens_for_user(user, non_gst_mode=non_gst_mode)
        data["access"] = tokens["access"]
        data["refresh"] = tokens["refresh"]
        return data



class AuditLogSerializer(serializers.ModelSerializer):
    """Serializes immutable audit trail entries."""

    class Meta:
        model = AuditLog
        fields = [
            "id",
            "user",
            "user_name",
            "action",
            "module",
            "record",
            "timestamp",
            "ip_address",
            "device",
            "description",
        ]
        read_only_fields = fields


class CompanySerializer(serializers.ModelSerializer):
    """Serializes company profile and branding."""

    class Meta:
        model = Company
        fields = [
            "name",
            "legal_name",
            "gstin",
            "email",
            "phone",
            "location",
            "city",
            "state",
            "state_code",
            "currency",
            "financial_year",
        ]


class SystemSettingSerializer(serializers.ModelSerializer):
    """Serializes module-specific system settings."""

    class Meta:
        model = SystemSetting
        fields = ["id", "section", "data", "created_at", "updated_at"]
        read_only_fields = ["id", "created_at", "updated_at"]


class NotificationSerializer(serializers.ModelSerializer):
    """
    Serializes in-app notifications conforming directly to frontend Notif interface in src/data/admin.ts.
    """

    cat = serializers.CharField(source="category")
    read = serializers.BooleanField(source="is_read")
    when = serializers.SerializerMethodField()
    is_broadcast = serializers.SerializerMethodField()

    class Meta:
        model = Notification
        fields = [
            "id",
            "cat",
            "category",
            "title",
            "body",
            "link",
            "read",
            "is_read",
            "is_broadcast",
            "when",
            "created_at",
        ]
        read_only_fields = ["id", "created_at", "when", "is_broadcast"]

    def get_is_broadcast(self, obj):
        return obj.user_id is None

    def get_when(self, obj):
        from django.utils import timezone

        diff = timezone.now() - obj.created_at
        seconds = int(diff.total_seconds())
        if seconds < 60:
            return "Just now"
        elif seconds < 3600:
            minutes = max(1, seconds // 60)
            return f"{minutes} min ago"
        elif seconds < 86400:
            hours = seconds // 3600
            return f"{hours} hour{'s' if hours > 1 else ''} ago"
        elif seconds < 172800:
            return "Yesterday"
        else:
            days = seconds // 86400
            return f"{days} days ago"


ALLOWED_DOCUMENT_EXTENSIONS = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".docx",
    ".doc",
    ".xlsx",
    ".xls",
    ".csv",
    ".txt",
    ".zip",
}
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024


class CompanyDocumentSerializer(serializers.ModelSerializer):
    """Serializer for CompanyDocument records with formatted fields."""

    by = serializers.SerializerMethodField()
    size = serializers.SerializerMethodField()
    date = serializers.SerializerMethodField()
    iso = serializers.SerializerMethodField()
    type = serializers.CharField(source="file_type", required=False)
    record = serializers.CharField(source="related_record", required=False)
    related = serializers.CharField(source="related_description", required=False)

    class Meta:
        from apps.core.models import CompanyDocument
        model = CompanyDocument
        fields = [
            "id",
            "code",
            "name",
            "file",
            "type",
            "category",
            "record",
            "related",
            "size",
            "size_bytes",
            "status",
            "by",
            "date",
            "iso",
            "created_at",
        ]
        read_only_fields = ["id", "code", "size", "size_bytes", "date", "iso", "created_at"]

    def get_by(self, obj) -> str:
        if obj.uploaded_by:
            return obj.uploaded_by.name or obj.uploaded_by.email
        return "System"

    def get_size(self, obj) -> str:
        bytes_val = obj.size_bytes or (obj.file.size if obj.file else 0)
        if bytes_val >= 1024 * 1024:
            return f"{(bytes_val / (1024 * 1024)):.1f} MB"
        elif bytes_val >= 1024:
            return f"{(bytes_val / 1024):.0f} KB"
        return f"{bytes_val} B"

    def get_date(self, obj) -> str:
        if not obj.created_at:
            return ""
        return obj.created_at.strftime("%d %b %Y")

    def get_iso(self, obj) -> str:
        if not obj.created_at:
            return ""
        return obj.created_at.strftime("%Y-%m-%d")

    def validate_file(self, file_obj):
        if not file_obj:
            return file_obj
        filename = (getattr(file_obj, "name", "") or "").strip()
        _, ext = os.path.splitext(filename.lower())
        if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
            raise serializers.ValidationError(
                f"File extension '{ext or 'none'}' is not allowed. Allowed types: {', '.join(sorted(ALLOWED_DOCUMENT_EXTENSIONS))}."
            )
        if getattr(file_obj, "size", 0) and file_obj.size > MAX_DOCUMENT_BYTES:
            raise serializers.ValidationError("Uploaded document exceeds maximum size of 20 MB.")
        return file_obj

    def create(self, validated_data):
        from django.utils import timezone

        file_obj = validated_data.get("file")
        if file_obj:
            validated_data["size_bytes"] = file_obj.size
            if not validated_data.get("name"):
                validated_data["name"] = file_obj.name
        if not validated_data.get("code"):
            validated_data["code"] = (
                f"DOC-{timezone.now().strftime('%Y%m')}-{uuid.uuid4().hex[:8].upper()}"
            )
        user = (
            self.context["request"].user
            if self.context.get("request") and self.context["request"].user.is_authenticated
            else None
        )
        validated_data["uploaded_by"] = user
        return super().create(validated_data)


class OrderHandoverNoteSerializer(serializers.ModelSerializer):
    """Serializes chronological rich-text handover entries for Sales & Production orders."""

    class Meta:
        from apps.core.models import OrderHandoverNote

        model = OrderHandoverNote
        fields = [
            "id",
            "sales_order",
            "production_order",
            "stage",
            "note_html",
            "author",
            "author_name",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "author", "author_name", "created_at", "updated_at"]

    def validate_note_html(self, value):
        from apps.common.utils import sanitize_rich_html

        cleaned = sanitize_rich_html(value)
        if not cleaned:
            raise serializers.ValidationError("Handover note cannot be empty.")
        return cleaned


