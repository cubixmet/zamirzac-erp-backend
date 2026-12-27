"""
Core domain models for Zamirzac Solutions ERP.

Includes:
- Role: Role-Based Access Control matrix matching frontend src/lib/access.tsx.
- Branch: Fully configurable branch/warehouse master entity.
- User: Custom User model authenticated via email.
- Company: Single-tenant configurable company branding and legal details.
- AuditLog: Immutable activity audit trail matching src/data/audit.ts.
"""

from django.contrib.auth.models import (
    AbstractBaseUser,
    BaseUserManager,
    PermissionsMixin,
)
from django.conf import settings
from django.db import models
from apps.common.models import BaseERPModel, TimeStampedModel


class Role(TimeStampedModel):
    """
    Role entity holding the 16x6 module permission matrix.
    Conforms to frontend `Matrix` in src/data/admin.ts:
    matrix: {
        "Accounting": {"View": true, "Create": true, ...},
        ...
    }
    """

    name = models.CharField(
        max_length=100, unique=True, help_text="Human-readable role title"
    )
    description = models.TextField(
        blank=True, help_text="Role responsibilities and access scope"
    )
    is_system = models.BooleanField(
        default=False, help_text="System-defined roles cannot be deleted"
    )
    matrix = models.JSONField(
        default=dict, blank=True, help_text="16x6 module permission dictionary"
    )

    class Meta:
        ordering = ["name"]
        verbose_name = "Role"
        verbose_name_plural = "Roles"

    def __str__(self):
        return self.name


class Branch(TimeStampedModel):
    """
    Configurable physical location, branch office, or warehouse.
    Replaces static hardcoded strings in frontend UI cards.
    """

    BRANCH_TYPES = [
        ("HQ", "Headquarters"),
        ("MANUFACTURING", "Manufacturing Unit"),
        ("DEPOT", "Depot / Sales Warehouse"),
        ("SALES_OFFICE", "Sales Office"),
    ]

    code = models.CharField(
        max_length=20,
        unique=True,
        db_index=True,
        help_text="Unique short code (e.g. KL-HQ)",
    )
    name = models.CharField(max_length=150, help_text="Descriptive branch name")
    branch_type = models.CharField(max_length=30, choices=BRANCH_TYPES, default="DEPOT")
    address = models.TextField(blank=True, help_text="Street address / building")
    city = models.CharField(max_length=100, default="Kozhikode")
    state = models.CharField(max_length=100, default="Kerala")
    state_code = models.CharField(max_length=10, default="32")
    gstin = models.CharField(
        max_length=15,
        blank=True,
        null=True,
        help_text="Branch-specific GSTIN if separately registered under GST",
    )
    is_active = models.BooleanField(default=True, db_index=True)

    # Attendance geofencing configuration (Haversine distance calculation)
    latitude = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True
    )
    longitude = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True
    )
    geofence_radius_meters = models.PositiveIntegerField(
        default=150, help_text="Allowed radius in meters for mobile punch"
    )

    class Meta:
        ordering = ["name"]
        verbose_name = "Branch"
        verbose_name_plural = "Branches"

    def __str__(self):
        return f"{self.name} ({self.code})"


class UserManager(BaseUserManager):
    """Custom manager enforcing email-based authentication and role assignment."""

    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError("An email address is required to create a user.")
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("status", "Active")

        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True.")

        if "role" not in extra_fields:
            admin_role = Role.objects.filter(name="Administrator").first()
            if admin_role:
                extra_fields["role"] = admin_role

        return self.create_user(email, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin, TimeStampedModel):
    """
    Primary user account model for Zamirzac Solutions ERP.
    Uses email as the unique login credential.
    """

    STATUS_CHOICES = [
        ("Active", "Active"),
        ("Inactive", "Inactive"),
        ("Invited", "Invited"),
    ]

    email = models.EmailField(unique=True, db_index=True, max_length=255)
    name = models.CharField(max_length=150, help_text="Full employee/user name")
    phone = models.CharField(
        max_length=25, blank=True, help_text="Contact telephone number"
    )
    department = models.CharField(
        max_length=100, blank=True, help_text="Assigned department"
    )

    role = models.ForeignKey(
        Role,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users",
        help_text="Assigned access control role",
    )
    branch = models.ForeignKey(
        Branch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users",
        help_text="Primary operating branch",
    )

    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="Active", db_index=True
    )
    is_staff = models.BooleanField(
        default=False, help_text="Allows access to Django administration"
    )
    is_active = models.BooleanField(
        default=True, help_text="Designates whether this user account is active"
    )
    two_factor_enabled = models.BooleanField(
        default=False, help_text="Two-factor authentication status flag"
    )

    objects: UserManager = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["name"]

    class Meta:
        ordering = ["name"]
        verbose_name = "User"
        verbose_name_plural = "Users"

    def __str__(self):
        return f"{self.name} <{self.email}>"


class Company(TimeStampedModel):
    """
    Singleton entity storing legal company configuration and branding.
    Can be updated dynamically via API without restarting the frontend or backend.
    """

    name = models.CharField(max_length=150, default="Zamirzac Solutions")
    legal_name = models.CharField(max_length=200, default="Zamirzac Solutions")
    gstin = models.CharField(
        max_length=15, blank=True, help_text="15-character Indian GSTIN"
    )
    email = models.EmailField(default="info@zamirzac.com")
    phone = models.CharField(max_length=25, default="+91 88916 33035")
    location = models.CharField(
        max_length=255, default="Zamirzac Solutions, Calicut, Kerala, India"
    )
    city = models.CharField(max_length=100, default="Calicut")
    state = models.CharField(max_length=100, default="Kerala")
    state_code = models.CharField(max_length=10, default="32")
    currency = models.CharField(max_length=10, default="INR")
    financial_year = models.CharField(max_length=20, default="FY 2026-27")

    class Meta:
        verbose_name = "Company Profile"
        verbose_name_plural = "Company Profile"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        # Enforce singleton pattern: only one company record exists
        self.pk = 1
        super().save(*args, **kwargs)


class SystemSetting(TimeStampedModel):
    """
    Section-based key-value configuration storage for ERP modules.
    Stores settings for: sales, purchase, inventory, manufacturing,
    communication, notifications, and system regional preferences.
    """

    section = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        help_text="Settings section identifier (e.g. sales, purchase, manufacturing)",
    )
    data = models.JSONField(
        default=dict,
        blank=True,
        help_text="JSON payload containing section configuration keys and values",
    )

    class Meta:
        ordering = ["section"]
        verbose_name = "System Setting"
        verbose_name_plural = "System Settings"

    def __str__(self):
        return f"Settings [{self.section}]"


class AuditLog(models.Model):
    """
    Immutable audit log recording user actions, matching src/data/audit.ts.
    """

    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    user_name = models.CharField(max_length=150, blank=True)
    action = models.CharField(max_length=100, db_index=True)
    module = models.CharField(max_length=100, db_index=True)
    record = models.CharField(max_length=100, blank=True, db_index=True)
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    device = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)

    class Meta:
        ordering = ["-timestamp"]
        verbose_name = "Audit Log Entry"
        verbose_name_plural = "Audit Log Entries"
        indexes = [
            models.Index(fields=["module", "-timestamp"], name="idx_auditlog_mod_time"),
            models.Index(fields=["user", "-timestamp"], name="idx_auditlog_user_time"),
        ]

    def __str__(self):
        return f"{self.action} by {self.user_name or 'System'} at {self.timestamp}"


class Notification(models.Model):
    """
    In-app notification entity matching frontend src/data/admin.ts: Notif.
    """

    CATEGORY_CHOICES = [
        ("System", "System"),
        ("Low stock", "Low stock"),
        ("Payment", "Payment"),
        ("Approval", "Approval"),
        ("Quotation", "Quotation"),
        ("Purchase", "Purchase"),
        ("Employee", "Employee"),
        ("Automation", "Automation"),
    ]

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="notifications",
        help_text="Target recipient; null means broadcast to all staff",
    )
    category = models.CharField(
        max_length=50,
        choices=CATEGORY_CHOICES,
        default="System",
        db_index=True,
    )
    title = models.CharField(max_length=255)
    body = models.TextField(blank=True)
    link = models.CharField(max_length=255, blank=True, default="")
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Notification"
        verbose_name_plural = "Notifications"
        indexes = [
            models.Index(fields=["user", "is_read", "-created_at"], name="idx_notif_user_read_time"),
        ]

    def __str__(self):
        return f"[{self.category}] {self.title}"


class CompanyDocument(BaseERPModel):
    """
    Enterprise document repository for attachments across customers,
    suppliers, sales, purchases, employees, and operations.
    """

    DOC_TYPES = [
        ("PDF", "PDF Document"),
        ("Image", "Image File"),
        ("Excel", "Spreadsheet"),
        ("Word", "Word Document"),
        ("ZIP", "Archive File"),
    ]

    CATEGORY_CHOICES = [
        ("Customers", "Customers"),
        ("Suppliers", "Suppliers"),
        ("Sales", "Sales"),
        ("Purchases", "Purchases"),
        ("Employees", "Employees"),
        ("Quotations", "Quotations"),
        ("Products", "Products"),
        ("Other", "Other"),
    ]

    STATUS_CHOICES = [
        ("Verified", "Verified"),
        ("Pending review", "Pending review"),
        ("Archived", "Archived"),
    ]

    code = models.CharField(max_length=50, unique=True, db_index=True)
    name = models.CharField(max_length=255)
    file = models.FileField(upload_to="documents/%Y/%m/", blank=True, null=True)
    file_type = models.CharField(max_length=20, choices=DOC_TYPES, default="PDF")
    category = models.CharField(max_length=50, choices=CATEGORY_CHOICES, default="Other", db_index=True)
    related_record = models.CharField(max_length=100, blank=True, default="—", db_index=True)
    related_description = models.CharField(max_length=255, blank=True, default="")
    size_bytes = models.PositiveBigIntegerField(default=0)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="Pending review", db_index=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="uploaded_company_documents",
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Company Document"
        verbose_name_plural = "Company Documents"

    def __str__(self):
        return f"{self.code} - {self.name} ({self.category})"


class OrderHandoverNote(TimeStampedModel):
    """
    Append-only shift/designer handover documentation attached to a Sales Order
    or Production Order so work-in-progress context is preserved across staff changes.
    """

    STAGE_CHOICES = [
        ("Design", "Design"),
        ("Proof Approval", "Proof Approval"),
        ("Pre-Press", "Pre-Press"),
        ("Production", "Production"),
        ("QC", "QC"),
        ("Packing", "Packing"),
        ("Handover", "Handover"),
    ]

    sales_order = models.ForeignKey(
        "sales.SalesOrder",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="handover_entries",
    )
    production_order = models.ForeignKey(
        "manufacturing.ProductionOrder",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="handover_entries",
    )
    stage = models.CharField(max_length=30, choices=STAGE_CHOICES, default="Design", db_index=True)
    note_html = models.TextField(help_text="Sanitized rich-text handover note")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="order_handover_notes",
    )
    author_name = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "Order Handover Note"
        verbose_name_plural = "Order Handover Notes"

    def __str__(self):
        ref = self.sales_order.code if self.sales_order else (self.production_order.code if self.production_order else "Order")
        return f"[{self.stage}] {ref} by {self.author_name or 'Staff'}"

