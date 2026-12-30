"""
Counterparty models for Zamirzac Solutions ERP.
Covers Customers, Suppliers, and Transporters.
Conforms strictly to frontend contracts in src/data/sales.ts and src/data/ops.ts.
"""

import hashlib
import struct
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import connection, models, transaction
from django.utils import timezone

from apps.common.models import BaseERPModel
from apps.core.models import AuditLog
from apps.parties.validators import (
    sanitize_beneficiary_name,
    validate_account_number,
    validate_ifsc_code,
)


class PartySequence(models.Model):
    """
    Atomic sequence tracker for concurrent-safe generation of Customer and Supplier codes.
    Uses select_for_update() row locking within an atomic transaction.
    Consistent with FinanceSequence, SalesSequence, and ManufacturingSequence.
    """

    prefix = models.CharField(max_length=20, unique=True, db_index=True)
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "Party Document Sequence"
        verbose_name_plural = "Party Document Sequences"

    @classmethod
    def next_code(cls, prefix: str, model_class, digits: int = 4) -> str:
        """
        Generates the next sequential code safely under concurrent database transactions
        using select_for_update() row locking.
        Preserves existing formatting (CUST-0001, SUP-001) and seeds from existing database records.
        Includes bounded retries for transient database lock contention.
        """
        import time
        from django.db import IntegrityError, OperationalError

        from django.db import connection

        if connection.vendor == "sqlite":
            with connection.cursor() as cursor:
                cursor.execute("PRAGMA busy_timeout = 30000")

        max_retries = 20
        for attempt in range(max_retries):
            try:
                with transaction.atomic():
                    try:
                        seq = cls.objects.select_for_update().get(prefix=prefix)
                    except cls.DoesNotExist:
                        try:
                            with transaction.atomic():
                                cls.objects.create(prefix=prefix, last_number=0)
                        except IntegrityError:
                            pass
                        seq = cls.objects.select_for_update().get(prefix=prefix)

                    if seq.last_number == 0:
                        last_id = (
                            model_class.objects.order_by("-id").values_list("id", flat=True).first()
                            or 0
                        )
                        seq.last_number = last_id

                    while True:
                        seq.last_number += 1
                        candidate = f"{prefix}-{seq.last_number:0{digits}d}"
                        if not model_class.objects.filter(code=candidate).exists():
                            break

                    seq.save(update_fields=["last_number"])
                    return candidate
            except OperationalError as exc:
                if "locked" in str(exc).lower() and attempt < max_retries - 1:
                    time.sleep(0.08 * (attempt + 1))
                    continue
                raise
        raise OperationalError(
            f"Could not generate next code for prefix '{prefix}' after {max_retries} retries due to lock contention."
        )


class Customer(BaseERPModel):
    """
    Customer entity for schools, colleges, institutions, businesses, and individuals.
    Matches frontend Customer interface in src/data/sales.ts.
    """

    CUSTOMER_TYPES = [
        ("School", "School"),
        ("College", "College"),
        ("Institution", "Institution"),
        ("Business", "Business"),
        ("Distributor", "Distributor"),
        ("Individual", "Individual"),
    ]

    STATUS_CHOICES = [
        ("Active", "Active"),
        ("Inactive", "Inactive"),
    ]

    code = models.CharField(
        max_length=20,
        unique=True,
        db_index=True,
        help_text="Customer code (e.g. CUS-1001)",
    )
    name = models.CharField(
        max_length=200, db_index=True, help_text="Full customer or institution name"
    )
    customer_type = models.CharField(
        max_length=30, choices=CUSTOMER_TYPES, default="School"
    )
    customer_group = models.CharField(
        max_length=100, blank=True, help_text="Market segment or group"
    )

    contact_person = models.CharField(
        max_length=150, blank=True, help_text="Primary contact person name"
    )
    phone = models.CharField(
        max_length=25, blank=True, help_text="Contact phone number"
    )
    whatsapp_opt_in = models.BooleanField(
        default=False, help_text="Customer agreed to receive WhatsApp updates on this phone number"
    )
    whatsapp_opt_in_at = models.DateTimeField(null=True, blank=True)
    email = models.EmailField(blank=True, help_text="Contact email address")

    address = models.TextField(
        blank=True, help_text="Billing / delivery street address"
    )
    city = models.CharField(max_length=100, db_index=True, blank=True)
    district = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, default="Kerala")
    state_code = models.CharField(max_length=10, default="32")

    gstin = models.CharField(
        max_length=15,
        null=True,
        blank=True,
        db_index=True,
        help_text="15-character Indian GSTIN (null for unregistered B2C)",
    )
    credit_limit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0.00,
        help_text="Maximum allowed outstanding credit limit in INR",
    )

    assigned_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="managed_customers",
        help_text="Sales representative or account owner",
    )
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="Active", db_index=True
    )

    class Meta(BaseERPModel.Meta):
        ordering = ["name"]
        verbose_name = "Customer"
        verbose_name_plural = "Customers"

    def __str__(self):
        return f"{self.name} ({self.code})"


class CustomerGroup(BaseERPModel):
    """
    Logical grouping of customers for price lists, default payment terms, and group reporting.
    Linked to Customer via group name while keeping Customer.customer_group backwards-compatible.
    """

    PAYMENT_TERMS_CHOICES = [
        ("Advance", "Advance"),
        ("15 days", "15 days"),
        ("30 days", "30 days"),
        ("45 days", "45 days"),
    ]

    name = models.CharField(
        max_length=100,
        unique=True,
        db_index=True,
        help_text="Unique customer group name (e.g. Schools & Colleges)",
    )
    price_list = models.CharField(
        max_length=100,
        blank=True,
        default="Standard",
        help_text="Price list label applied to customers in this group",
    )
    payment_terms = models.CharField(
        max_length=50,
        choices=PAYMENT_TERMS_CHOICES,
        default="30 days",
        help_text="Default payment terms for this group",
    )
    description = models.TextField(blank=True, help_text="Optional group notes")

    class Meta(BaseERPModel.Meta):
        ordering = ["name"]
        verbose_name = "Customer Group"
        verbose_name_plural = "Customer Groups"

    def __str__(self):
        return self.name


class Supplier(BaseERPModel):
    """
    Supplier entity for card materials, ribbons, lanyards, fittings, and consumables.
    Matches frontend Supplier interface in src/data/ops.ts.
    """

    TERMS_CHOICES = [
        ("Advance", "Advance Payment"),
        ("15 days", "15 Days Credit"),
        ("30 days", "30 Days Credit"),
        ("45 days", "45 Days Credit"),
    ]

    STATUS_CHOICES = [
        ("Active", "Active"),
        ("Inactive", "Inactive"),
    ]

    code = models.CharField(
        max_length=20,
        unique=True,
        db_index=True,
        help_text="Supplier code (e.g. SUP-201)",
    )
    name = models.CharField(
        max_length=200, db_index=True, help_text="Supplier business name"
    )
    category = models.CharField(
        max_length=100,
        blank=True,
        help_text="Product category provided (e.g. PVC & overlay)",
    )

    contact_person = models.CharField(
        max_length=150, blank=True, help_text="Key sales contact"
    )
    phone = models.CharField(
        max_length=25, blank=True, help_text="Telephone / mobile number"
    )
    email = models.EmailField(blank=True, help_text="Supplier sales email")

    address = models.TextField(blank=True, help_text="Factory / warehouse address")
    city = models.CharField(max_length=100, db_index=True, blank=True)
    state = models.CharField(max_length=100, default="Kerala")
    state_code = models.CharField(max_length=10, default="32")

    gstin = models.CharField(
        max_length=15,
        null=True,
        blank=True,
        db_index=True,
        help_text="Supplier 15-character GSTIN",
    )
    payment_terms = models.CharField(
        max_length=30, choices=TERMS_CHOICES, default="30 days"
    )
    rating = models.PositiveSmallIntegerField(
        default=5,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
        help_text="Supplier rating from 1 to 5 stars",
    )
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="Active", db_index=True
    )

    class Meta(BaseERPModel.Meta):
        ordering = ["name"]
        verbose_name = "Supplier"
        verbose_name_plural = "Suppliers"

    def __str__(self):
        return f"{self.name} ({self.code})"


class Transporter(BaseERPModel):
    """
    Transporter / logistics provider entity for delivery dispatches.
    """

    STATUS_CHOICES = [
        ("Active", "Active"),
        ("Inactive", "Inactive"),
    ]

    code = models.CharField(
        max_length=20,
        unique=True,
        db_index=True,
        help_text="Transporter code (e.g. TRN-01)",
    )
    name = models.CharField(max_length=200, help_text="Courier or freight agency name")
    contact_person = models.CharField(max_length=150, blank=True)
    phone = models.CharField(max_length=25, blank=True)
    gstin = models.CharField(max_length=15, null=True, blank=True)
    vehicle_types = models.CharField(
        max_length=150, blank=True, help_text="e.g. 2-Wheeler, Van, Parcel Truck"
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="Active")

    class Meta(BaseERPModel.Meta):
        ordering = ["name"]
        verbose_name = "Transporter"
        verbose_name_plural = "Transporters"

    def __str__(self):
        return f"{self.name} ({self.code})"


class AbstractBeneficiaryBankAccount(BaseERPModel):
    """
    Abstract base defining standardized validation, normalization,
    and fields for banking payees in Zamirzac Solutions ERP.
    Serves as the template for SupplierBankAccount (Phase A)
    and EmployeeBankAccount (Phase 6 HR).
    """

    ACCOUNT_TYPES = [
        ("Current", "Current Account"),
        ("Savings", "Savings Account"),
        ("Cash Credit", "Cash Credit Account"),
        ("Overdraft", "Overdraft Account"),
    ]

    VERIFICATION_STATUSES = [
        ("Unverified", "Unverified"),
        ("Pending Verification", "Pending Verification"),
        ("Verified", "Verified"),
        ("Rejected", "Rejected"),
    ]

    VERIFICATION_METHODS = [
        ("None", "None"),
        ("Manual Cheque", "Cancelled Cheque Verified"),
        ("Bank Statement", "Bank Statement Verified"),
        ("Penny Drop API", "Penny Drop API Verified"),
    ]

    beneficiary_name = models.CharField(
        max_length=200,
        help_text="Beneficiary name exactly as registered with receiving bank",
    )
    account_number = models.CharField(
        max_length=50,
        help_text="Bank account number (numeric digits only; exposed masked in ordinary APIs)",
    )
    ifsc_code = models.CharField(
        max_length=20,
        db_index=True,
        help_text="11-character Indian Financial System Code (IFSC)",
    )
    bank_name = models.CharField(
        max_length=150,
        help_text="Receiving financial institution (e.g. Federal Bank, SBI)",
    )
    branch_name = models.CharField(
        max_length=150,
        blank=True,
        help_text="Bank branch location",
    )
    account_type = models.CharField(
        max_length=30,
        choices=ACCOUNT_TYPES,
        default="Current",
    )
    is_primary = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Primary disbursement account for this counterparty",
    )

    # Verification subsystem
    verification_status = models.CharField(
        max_length=30,
        choices=VERIFICATION_STATUSES,
        default="Unverified",
        db_index=True,
    )
    verification_method = models.CharField(
        max_length=30,
        choices=VERIFICATION_METHODS,
        default="None",
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(app_label)s_%(class)s_verifications",
    )
    rejection_reason = models.TextField(
        blank=True,
        help_text="Mandatory explanation if verification was rejected",
    )

    # Compliance & fraud subsystem
    duplicate_detected = models.BooleanField(
        default=False,
        help_text="True if this account/IFSC combination is shared with another party",
    )
    compliance_notes = models.TextField(
        blank=True,
        help_text="Justification memo approving a shared or high-risk bank account",
    )

    class Meta(BaseERPModel.Meta):
        abstract = True

    def clean(self):
        super().clean()
        if self.beneficiary_name:
            self.beneficiary_name = sanitize_beneficiary_name(self.beneficiary_name)
        if self.account_number:
            self.account_number = validate_account_number(self.account_number)
        if self.ifsc_code:
            self.ifsc_code = validate_ifsc_code(self.ifsc_code)

        # Enforce verification state invariants
        if self.verification_status == "Unverified":
            if self.verification_method != "None":
                raise ValidationError(
                    {
                        "verification_method": "Unverified accounts must have verification method 'None'."
                    }
                )
            if self.verified_by or self.verified_at:
                raise ValidationError(
                    {
                        "verification_status": "Unverified accounts cannot have verification timestamps or users."
                    }
                )

        elif self.verification_status == "Verified":
            if self.verification_method == "None":
                raise ValidationError(
                    {
                        "verification_method": "A valid verification method is required to mark an account as Verified."
                    }
                )
            if not self.verified_by:
                raise ValidationError(
                    {
                        "verified_by": "Verified accounts must record the authorizing user."
                    }
                )
            if not self.verified_at:
                self.verified_at = timezone.now()

        elif self.verification_status == "Rejected":
            if not self.rejection_reason:
                raise ValidationError(
                    {
                        "rejection_reason": "A rejection reason is mandatory when verification is rejected."
                    }
                )


def compute_bank_credential_lock_key(account_number: str, ifsc_code: str) -> int:
    """
    Computes a deterministic signed 64-bit integer from normalized credentials
    for PostgreSQL transaction advisory locking.
    Range: [-2^63, 2^63 - 1].
    """
    raw = f"{account_number.strip().upper()}:{ifsc_code.strip().upper()}".encode("utf-8")
    digest = hashlib.blake2b(raw, digest_size=8).digest()
    return struct.unpack(">q", digest)[0]


class SupplierBankAccount(AbstractBeneficiaryBankAccount):
    """
    Normalized bank account master for external Suppliers.
    Enforces partial unique constraints for primary accounts and anti-duplicate rules.
    """

    supplier = models.ForeignKey(
        "parties.Supplier",
        on_delete=models.PROTECT,
        related_name="bank_accounts",
        help_text="Vendor entity owning this bank account",
    )

    class Meta(AbstractBeneficiaryBankAccount.Meta):
        ordering = ["-is_primary", "-id"]
        verbose_name = "Supplier Bank Account"
        verbose_name_plural = "Supplier Bank Accounts"
        constraints = [
            # Constraint 1: Exactly one active primary account per supplier
            models.UniqueConstraint(
                fields=["supplier"],
                condition=models.Q(is_primary=True, is_active=True),
                name="unique_active_primary_supplier_bank_account",
            ),
            # Constraint 2: Prevent duplicate active registration of identical account+IFSC under the same supplier
            models.UniqueConstraint(
                fields=["supplier", "account_number", "ifsc_code"],
                condition=models.Q(is_active=True),
                name="unique_active_supplier_account_ifsc",
            ),
        ]

    def __str__(self):
        return f"{self.bank_name} ({self.ifsc_code}) - {self.beneficiary_name}"

    def clean(self):
        super().clean()
        # Cross-supplier duplicate account detection (Fraud prevention flag)
        if self.account_number and self.ifsc_code and self.supplier_id:
            duplicate_exists = (
                SupplierBankAccount.objects.filter(
                    account_number=self.account_number,
                    ifsc_code=self.ifsc_code,
                    is_active=True,
                )
                .exclude(supplier_id=self.supplier_id)
                .exists()
            )
            if duplicate_exists:
                self.duplicate_detected = True

    def save(self, *args, **kwargs):
        """
        Persists bank account with transaction-scoped PostgreSQL advisory locking
        to serialize concurrent cross-supplier duplicate detection and prevent TOCTOU race conditions.
        """
        update_fields = kwargs.get("update_fields")
        should_check_credentials = (
            update_fields is None
            or any(
                f in update_fields
                for f in ["account_number", "ifsc_code", "supplier", "is_active"]
            )
        )

        with transaction.atomic():
            if (
                should_check_credentials
                and self.account_number
                and self.ifsc_code
                and self.supplier_id
            ):
                from apps.parties.validators import (
                    validate_account_number,
                    validate_ifsc_code,
                )

                norm_acc = validate_account_number(self.account_number)
                norm_ifsc = validate_ifsc_code(self.ifsc_code)
                self.account_number = norm_acc
                self.ifsc_code = norm_ifsc

                # Deterministic lock acquisition order for creates and credential updates
                keys_to_lock = [compute_bank_credential_lock_key(norm_acc, norm_ifsc)]
                if self.pk:
                    old_rec = (
                        SupplierBankAccount.objects.filter(pk=self.pk)
                        .values("account_number", "ifsc_code")
                        .first()
                    )
                    if old_rec:
                        old_acc = old_rec["account_number"]
                        old_ifsc = old_rec["ifsc_code"]
                        if (old_acc, old_ifsc) != (norm_acc, norm_ifsc):
                            keys_to_lock.append(
                                compute_bank_credential_lock_key(old_acc, old_ifsc)
                            )

                # Sort to enforce strict global lock ordering and eliminate AB-BA deadlocks
                for lock_key in sorted(set(keys_to_lock)):
                    if connection.vendor == "postgresql":
                        with connection.cursor() as cursor:
                            cursor.execute("SET LOCAL lock_timeout = '3000ms';")
                            cursor.execute(
                                "SELECT pg_advisory_xact_lock(%s);", [lock_key]
                            )

                # Supplier row lock (Level 2)
                if connection.vendor == "postgresql":
                    Supplier.objects.select_for_update().filter(
                        id=self.supplier_id
                    ).first()

                # Duplicate detection serialized under advisory lock
                if self.is_active:
                    duplicate_exists = (
                        SupplierBankAccount.objects.filter(
                            account_number=norm_acc,
                            ifsc_code=norm_ifsc,
                            is_active=True,
                        )
                        .exclude(supplier_id=self.supplier_id)
                        .exists()
                    )
                    if duplicate_exists and not self.compliance_notes:
                        self.duplicate_detected = True

            super().save(*args, **kwargs)


def set_primary_supplier_bank_account(
    supplier_id: int, target_account_id: int, user=None
) -> SupplierBankAccount:
    """
    Transaction-safely promotes target_account to primary while demoting any existing
    primary accounts for this supplier.
    Serializes via Supplier row lock and writes explicit AuditLog entries.
    Rejects inactive accounts, unverified accounts, and unapproved shared accounts
    before demoting existing primaries to preserve integrity.
    """
    with transaction.atomic():
        supplier = Supplier.objects.select_for_update().get(id=supplier_id)

        target_account = SupplierBankAccount.objects.select_for_update().get(
            id=target_account_id, supplier=supplier
        )
        if not target_account.is_active:
            raise ValidationError(
                "Cannot designate a deactivated bank account as the primary account."
            )
        if target_account.verification_status != "Verified":
            raise ValidationError(
                "Cannot designate an unverified bank account as the primary account."
            )
        if target_account.duplicate_detected and not target_account.compliance_notes:
            raise ValidationError(
                "Cannot designate an unapproved shared bank account as the primary account."
            )

        # Identify and demote existing primary accounts
        old_primaries = list(
            SupplierBankAccount.objects.select_for_update()
            .filter(supplier=supplier, is_primary=True, is_active=True)
            .exclude(id=target_account_id)
        )
        for old_account in old_primaries:
            old_account.is_primary = False
            old_account.save(update_fields=["is_primary", "updated_at"])
            AuditLog.objects.create(
                user=user,
                user_name=getattr(user, "name", "System") if user else "System",
                action="DemotePrimaryBankAccount",
                module="Purchase",
                record=f"ACC-{old_account.id}",
                description=f"Demoted primary bank account ID {old_account.id} for Supplier {supplier.code}.",
            )

        # Promote target account
        target_account.is_primary = True
        target_account.save(update_fields=["is_primary", "updated_at"])
        AuditLog.objects.create(
            user=user,
            user_name=getattr(user, "name", "System") if user else "System",
            action="SetPrimaryBankAccount",
            module="Purchase",
            record=f"ACC-{target_account.id}",
            description=f"Set bank account ID {target_account.id} as primary for Supplier {supplier.code}.",
        )

        return target_account
