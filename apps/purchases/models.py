"""
Procurement and Purchase models for Zamirzac Solutions ERP.
Covers Purchase Orders, Purchase Bills, Purchase Returns, and sequential numbering.
Conforms strictly to frontend contracts in src/data/ops.ts and approved business rules.
"""

from decimal import Decimal
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from apps.common.models import BaseERPModel, format_monthly_doc_prefix


class PurchaseSequence(models.Model):
    """
    Atomic sequence tracker for concurrent-safe document code generation.
    Supports formats like PO-0001, BILL-DEC-2026-0001, PR-0001.
    """

    prefix = models.CharField(max_length=20, unique=True, db_index=True)
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "Purchase Document Sequence"
        verbose_name_plural = "Purchase Document Sequences"

    @classmethod
    def next_code(cls, prefix: str, doc_date=None, monthly: bool = False) -> str:
        """
        Generates the next sequential code safely under concurrent database transactions
        using select_for_update() row locking.
        """
        resolved_prefix = format_monthly_doc_prefix(prefix, doc_date) if monthly else prefix
        with transaction.atomic():
            seq, _ = cls.objects.select_for_update().get_or_create(prefix=resolved_prefix)
            seq.last_number += 1
            seq.save(update_fields=["last_number"])
            return f"{resolved_prefix}-{seq.last_number:04d}"


def calculate_line_taxes(
    taxable_amount: Decimal,
    tax_rate: Decimal,
    branch_state_code: str | None,
    supplier_state_code: str | None,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """
    Computes total tax and splits into CGST/SGST or IGST based on counterparty state codes.
    Returns: (tax_amount, cgst_amount, sgst_amount, igst_amount)
    """
    tax_amount = round(taxable_amount * (tax_rate / Decimal("100.00")), 2)
    zero = Decimal("0.00")

    if not branch_state_code or not supplier_state_code:
        # Place of supply or registration state is missing/indeterminate.
        # Do not silently infer split; record total tax with zero splits.
        return tax_amount, zero, zero, zero

    b_state = branch_state_code.strip()
    s_state = supplier_state_code.strip()

    if b_state == s_state:
        # Intra-state supply: 50% CGST + 50% SGST
        cgst = round(tax_amount / Decimal("2.00"), 2)
        sgst = tax_amount - cgst
        return tax_amount, cgst, sgst, zero
    else:
        # Inter-state supply: 100% IGST
        return tax_amount, zero, zero, tax_amount


class PurchaseOrder(BaseERPModel):
    """
    Purchase Order (PO) issued to a supplier for raw materials or consumables.
    Matches frontend PO interface in src/data/ops.ts.
    """

    STATUS_CHOICES = [
        ("Draft", "Draft"),
        ("Sent", "Sent"),
        ("Partially Received", "Partially Received"),
        ("Received", "Received"),
        ("Cancelled", "Cancelled"),
    ]

    ORDER_MODE_CHOICES = [
        ("RFQ", "Order List (No Price)"),
        ("Priced", "Standard Priced PO"),
    ]

    code = models.CharField(
        max_length=30,
        unique=True,
        blank=True,
        db_index=True,
        help_text="Unique PO number (e.g. PO-0001, PO-460)",
    )
    order_mode = models.CharField(
        max_length=20,
        choices=ORDER_MODE_CHOICES,
        default="Priced",
        db_index=True,
        help_text="RFQ hides unit rates/totals (clean supplier order list); Priced shows rates & GST totals",
    )
    supplier = models.ForeignKey(
        "parties.Supplier",
        on_delete=models.PROTECT,
        related_name="purchase_orders",
        help_text="Vendor to whom order is placed",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="purchase_orders",
        help_text="Receiving branch or warehouse destination",
    )
    order_date = models.DateField(help_text="Date order was placed")
    expected_delivery_date = models.DateField(
        null=True, blank=True, help_text="Promised or expected receipt date"
    )
    status = models.CharField(
        max_length=30, choices=STATUS_CHOICES, default="Draft", db_index=True
    )
    notes = models.TextField(blank=True, help_text="Delivery notes or instructions")

    gross_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    discount_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    taxable_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    tax_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    cgst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    sgst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    igst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    total_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_purchase_orders",
    )

    class Meta:
        ordering = ["-order_date", "-id"]
        verbose_name = "Purchase Order"
        verbose_name_plural = "Purchase Orders"

    def __str__(self):
        return f"{self.code} - {self.supplier.name}"

    def recalculate_totals(self):
        """Re-sums all associated lines and sets header financial amounts."""
        gross = Decimal("0.00")
        disc = Decimal("0.00")
        taxable = Decimal("0.00")
        tax = Decimal("0.00")
        cgst = Decimal("0.00")
        sgst = Decimal("0.00")
        igst = Decimal("0.00")
        total = Decimal("0.00")

        for line in self.lines.all():
            gross += line.gross_amount
            disc += line.discount_amount
            taxable += line.taxable_amount
            tax += line.tax_amount
            cgst += line.cgst_amount
            sgst += line.sgst_amount
            igst += line.igst_amount
            total += line.line_total

        self.gross_amount = gross
        self.discount_amount = disc
        self.taxable_amount = taxable
        self.tax_amount = tax
        self.cgst_amount = cgst
        self.sgst_amount = sgst
        self.igst_amount = igst
        self.total_amount = total


class PurchaseOrderLine(models.Model):
    """
    Individual item line in a Purchase Order.
    Rates are GST-exclusive base prices.
    """

    order = models.ForeignKey(
        PurchaseOrder, on_delete=models.CASCADE, related_name="lines"
    )
    item = models.ForeignKey(
        "catalog.Item",
        on_delete=models.PROTECT,
        related_name="po_lines",
        help_text="Procured item / material",
    )
    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
    )
    unit_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="GST-exclusive unit price",
    )
    discount_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("100.00")),
        ],
    )
    tax_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("18.00"),
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("100.00")),
        ],
    )

    gross_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    discount_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    taxable_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    tax_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    cgst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    sgst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    igst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    line_total = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    notes = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "Purchase Order Line"
        verbose_name_plural = "Purchase Order Lines"

    def compute_amounts(
        self, branch_state: str | None = None, supplier_state: str | None = None
    ):
        """Calculates line financial amounts server-side using Decimal."""
        gross = round(self.quantity * self.unit_price, 2)
        disc = round(gross * (self.discount_percentage / Decimal("100.00")), 2)
        taxable = gross - disc

        tax, cgst, sgst, igst = calculate_line_taxes(
            taxable, self.tax_rate, branch_state, supplier_state
        )

        self.gross_amount = gross
        self.discount_amount = disc
        self.taxable_amount = taxable
        self.tax_amount = tax
        self.cgst_amount = cgst
        self.sgst_amount = sgst
        self.igst_amount = igst
        self.line_total = taxable + tax


class PurchaseBill(BaseERPModel):
    """
    Purchase Bill / Supplier Invoice received from a vendor.
    Decouples operational stage from financial payment status.
    """

    STAGE_CHOICES = [
        ("Draft", "Draft"),
        ("Under review", "Under review"),
        ("Confirmed", "Confirmed"),
        ("Posted", "Posted"),
    ]

    PAYMENT_STATUS_CHOICES = [
        ("Pending", "Pending"),
        ("Partial", "Partial"),
        ("Paid", "Paid"),
        ("Overdue", "Overdue"),
    ]

    code = models.CharField(
        max_length=30,
        unique=True,
        blank=True,
        db_index=True,
        help_text="Internal Bill number (e.g. BILL-0001, BILL-1190)",
    )
    supplier_bill_no = models.CharField(
        max_length=100, blank=True, help_text="Supplier's original invoice number"
    )
    supplier = models.ForeignKey(
        "parties.Supplier",
        on_delete=models.PROTECT,
        related_name="purchase_bills",
        help_text="Vendor who issued the bill",
    )
    purchase_order = models.ForeignKey(
        PurchaseOrder,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="bills",
        help_text="Optional upstream purchase order",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="purchase_bills",
    )
    bill_date = models.DateField(help_text="Supplier invoice date")
    due_date = models.DateField(null=True, blank=True, help_text="Payment due date")
    stage = models.CharField(
        max_length=30, choices=STAGE_CHOICES, default="Draft", db_index=True
    )
    payment_status = models.CharField(
        max_length=30,
        choices=PAYMENT_STATUS_CHOICES,
        default="Pending",
        db_index=True,
    )
    source = models.CharField(
        max_length=30, default="Manual", help_text="Manual or AI extracted"
    )

    gross_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    discount_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    taxable_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    tax_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    cgst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    sgst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    igst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    total_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    paid_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    balance_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-bill_date", "-id"]
        verbose_name = "Purchase Bill"
        verbose_name_plural = "Purchase Bills"
        indexes = [
            models.Index(fields=["stage", "-bill_date"], name="idx_purchbill_stage_date"),
            models.Index(fields=["balance_amount"], name="idx_purchbill_balance"),
        ]

    def __str__(self):
        return f"{self.code} - {self.supplier.name} ({self.stage})"

    def recalculate_totals(self):
        """Re-sums lines and enforces balance calculation: balance = total - paid."""
        gross = Decimal("0.00")
        disc = Decimal("0.00")
        taxable = Decimal("0.00")
        tax = Decimal("0.00")
        cgst = Decimal("0.00")
        sgst = Decimal("0.00")
        igst = Decimal("0.00")
        total = Decimal("0.00")

        for line in self.lines.all():
            gross += line.gross_amount
            disc += line.discount_amount
            taxable += line.taxable_amount
            tax += line.tax_amount
            cgst += line.cgst_amount
            sgst += line.sgst_amount
            igst += line.igst_amount
            total += line.line_total

        returned_credits = (
            self.returns.filter(status__in=["Approved", "Debit note issued"]).aggregate(
                t=models.Sum("total_amount")
            )["t"]
            or Decimal("0.00")
        ) if self.pk else Decimal("0.00")

        self.gross_amount = gross
        self.discount_amount = disc
        self.taxable_amount = taxable
        self.tax_amount = tax
        self.cgst_amount = cgst
        self.sgst_amount = sgst
        self.igst_amount = igst
        self.total_amount = total

        # Enforce consistent balance calculation (respecting paid + approved debit notes)
        self.balance_amount = max(
            Decimal("0.00"), self.total_amount - self.paid_amount - returned_credits
        )
        settled_total = self.paid_amount + returned_credits
        if settled_total >= self.total_amount and self.total_amount > Decimal("0.00"):
            self.payment_status = "Paid"
        elif self.paid_amount > Decimal("0.00") or returned_credits > Decimal("0.00"):
            self.payment_status = "Partial"
        else:
            if self.payment_status not in ["Overdue"]:
                self.payment_status = "Pending"


class PurchaseBillLine(models.Model):
    """
    Individual item line in a Purchase Bill.
    """

    bill = models.ForeignKey(
        PurchaseBill, on_delete=models.CASCADE, related_name="lines"
    )
    item = models.ForeignKey(
        "catalog.Item", on_delete=models.PROTECT, related_name="bill_lines"
    )
    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
    )
    unit_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    discount_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("100.00")),
        ],
    )
    tax_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("18.00"),
        validators=[
            MinValueValidator(Decimal("0.00")),
            MaxValueValidator(Decimal("100.00")),
        ],
    )

    gross_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    discount_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    taxable_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    tax_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    cgst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    sgst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    igst_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    line_total = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )

    class Meta:
        ordering = ["id"]
        verbose_name = "Purchase Bill Line"
        verbose_name_plural = "Purchase Bill Lines"

    def compute_amounts(
        self, branch_state: str | None = None, supplier_state: str | None = None
    ):
        """Calculates line financial amounts server-side using Decimal."""
        gross = round(self.quantity * self.unit_price, 2)
        disc = round(gross * (self.discount_percentage / Decimal("100.00")), 2)
        taxable = gross - disc

        tax, cgst, sgst, igst = calculate_line_taxes(
            taxable, self.tax_rate, branch_state, supplier_state
        )

        self.gross_amount = gross
        self.discount_amount = disc
        self.taxable_amount = taxable
        self.tax_amount = tax
        self.cgst_amount = cgst
        self.sgst_amount = sgst
        self.igst_amount = igst
        self.line_total = taxable + tax


class PurchaseReturn(BaseERPModel):
    """
    Purchase Return (Debit Note Request) raised against a Purchase Bill.
    Enforces strict returnable quantity validation.
    """

    STATUS_CHOICES = [
        ("Pending", "Pending"),
        ("Approved", "Approved"),
        ("Debit note issued", "Debit note issued"),
        ("Rejected", "Rejected"),
    ]

    code = models.CharField(
        max_length=30,
        unique=True,
        blank=True,
        db_index=True,
        help_text="Return identifier (e.g. PR-0001, PR-88)",
    )
    bill = models.ForeignKey(
        PurchaseBill,
        on_delete=models.PROTECT,
        related_name="returns",
        help_text="Original Purchase Bill being returned against",
    )
    return_date = models.DateField(help_text="Date return was initiated")
    reason = models.CharField(
        max_length=255, help_text="Rejection or damage justification"
    )
    status = models.CharField(
        max_length=30, choices=STATUS_CHOICES, default="Pending", db_index=True
    )
    total_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-return_date", "-id"]
        verbose_name = "Purchase Return"
        verbose_name_plural = "Purchase Returns"

    def __str__(self):
        return f"{self.code} against {self.bill.code} ({self.status})"

    def recalculate_totals(self):
        self.total_amount = sum(
            (line.line_total for line in self.lines.all()), Decimal("0.00")
        )


class PurchaseReturnLine(models.Model):
    """
    Individual item line in a Purchase Return.
    Must be validated against original Purchase Bill lines and remaining returnable quantity.
    """

    return_order = models.ForeignKey(
        PurchaseReturn, on_delete=models.CASCADE, related_name="lines"
    )
    item = models.ForeignKey(
        "catalog.Item", on_delete=models.PROTECT, related_name="return_lines"
    )
    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
    )
    unit_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    tax_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("18.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    tax_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    line_total = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    reason = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "Purchase Return Line"
        verbose_name_plural = "Purchase Return Lines"

    def compute_amounts(self):
        taxable = round(self.quantity * self.unit_price, 2)
        tax = round(taxable * (self.tax_rate / Decimal("100.00")), 2)
        self.tax_amount = tax
        self.line_total = taxable + tax
