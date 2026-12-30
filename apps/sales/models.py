"""
Sales and Quotation models for Zamirzac Solutions ERP.
Covers Quotations, Sales Orders, Sales Invoices, and Sales Returns.
Conforms strictly to frontend contracts in src/data/sales.ts and approved business rules.
"""

from decimal import Decimal
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from apps.common.gst import gst_registered
from apps.common.models import BaseERPModel, format_monthly_doc_prefix


class SalesSequence(models.Model):
    """
    Atomic sequence tracker for concurrent-safe sales document code generation.
    Supports formats like QT-0001, SO-0001, INV-DEC-2026-0001, SR-0001.
    """

    prefix = models.CharField(max_length=20, unique=True, db_index=True)
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "Sales Document Sequence"
        verbose_name_plural = "Sales Document Sequences"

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
    customer_state_code: str | None,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """
    Computes total tax and splits into CGST/SGST or IGST based on counterparty state codes.
    Returns: (tax_amount, cgst_amount, sgst_amount, igst_amount)
    """
    tax_amount = round(taxable_amount * (tax_rate / Decimal("100.00")), 2)
    zero = Decimal("0.00")

    if not branch_state_code or not customer_state_code:
        # Place of supply or registration state is missing/indeterminate.
        # Do not silently infer split; record total tax with zero splits.
        return tax_amount, zero, zero, zero

    b_state = branch_state_code.strip()
    c_state = customer_state_code.strip()

    if b_state == c_state:
        # Intra-state supply: 50% CGST + 50% SGST
        cgst = round(tax_amount / Decimal("2.00"), 2)
        sgst = tax_amount - cgst
        return tax_amount, cgst, sgst, zero
    else:
        # Inter-state supply: 100% IGST
        return tax_amount, zero, zero, tax_amount


class Quotation(BaseERPModel):
    """
    Quotation / Price Estimate issued to a customer.
    Does not update inventory or accounts.
    Matches frontend Quotation interface in src/data/sales.ts.
    """

    STATUS_CHOICES = [
        ("Draft", "Draft"),
        ("Sent", "Sent"),
        ("Accepted", "Accepted"),
        ("Rejected", "Rejected"),
        ("Expired", "Expired"),
        ("Converted", "Converted"),
    ]

    code = models.CharField(
        max_length=30,
        unique=True,
        blank=True,
        db_index=True,
        help_text="Unique Quote number (e.g. QT-0001, QT-340)",
    )
    customer = models.ForeignKey(
        "parties.Customer",
        on_delete=models.PROTECT,
        related_name="quotations",
        help_text="Target customer or institution",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="quotations",
        help_text="Issuing branch",
    )
    quotation_date = models.DateField(help_text="Date quotation was issued")
    valid_till = models.DateField(
        null=True, blank=True, help_text="Quotation validity deadline"
    )
    status = models.CharField(
        max_length=30, choices=STATUS_CHOICES, default="Draft", db_index=True
    )
    assigned_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="managed_quotations",
        help_text="Sales representative handling the quote",
    )
    terms = models.TextField(blank=True, help_text="Payment and commercial terms")
    notes = models.TextField(blank=True, help_text="Internal notes or specifications")
    converted_to = models.CharField(
        max_length=50,
        blank=True,
        help_text="Reference code of the invoice or order created upon conversion",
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

    class Meta:
        ordering = ["-quotation_date", "-id"]
        verbose_name = "Quotation"
        verbose_name_plural = "Quotations"

    def __str__(self):
        return f"{self.code} - {self.customer.name} ({self.status})"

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


class QuotationTemplate(BaseERPModel):
    """Reusable item-bundle template for creating customer quotations quickly."""

    code = models.CharField(max_length=30, unique=True, blank=True, db_index=True)
    name = models.CharField(max_length=200, unique=True)
    description = models.TextField(blank=True)
    default_terms = models.TextField(blank=True)
    usage_count = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name", "id"]
        verbose_name = "Quotation Template"
        verbose_name_plural = "Quotation Templates"

    def __str__(self):
        return f"{self.code} - {self.name}" if self.code else self.name


class QuotationTemplateLine(models.Model):
    """Item line inside a QuotationTemplate."""

    template = models.ForeignKey(
        QuotationTemplate, on_delete=models.CASCADE, related_name="lines"
    )
    item = models.ForeignKey(
        "catalog.Item",
        on_delete=models.PROTECT,
        related_name="quotation_template_lines",
    )
    description = models.CharField(max_length=255, blank=True)
    quantity = models.DecimalField(
        max_digits=12, decimal_places=3, validators=[MinValueValidator(Decimal("0.001"))]
    )
    unit_price = models.DecimalField(
        max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0.00"))]
    )
    discount_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00")), MaxValueValidator(Decimal("100.00"))],
    )
    tax_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("18.00"),
        validators=[MinValueValidator(Decimal("0.00")), MaxValueValidator(Decimal("100.00"))],
    )

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.template.name} - {self.item.code} ({self.quantity})"


class QuotationLine(models.Model):
    """
    Individual product or service item line in a Quotation.
    Rates are GST-exclusive base prices.
    """

    quotation = models.ForeignKey(
        Quotation, on_delete=models.CASCADE, related_name="lines"
    )
    item = models.ForeignKey(
        "catalog.Item",
        on_delete=models.PROTECT,
        related_name="quotation_lines",
        help_text="Quoted product or service",
    )
    description = models.CharField(max_length=255, blank=True)
    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
    )
    unit_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="GST-exclusive unit rate",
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
        verbose_name = "Quotation Line"
        verbose_name_plural = "Quotation Lines"

    def compute_amounts(
        self, branch_state: str | None = None, customer_state: str | None = None
    ):
        gross = round(self.quantity * self.unit_price, 2)
        disc = round(gross * (self.discount_percentage / Decimal("100.00")), 2)
        taxable = gross - disc
        if not gst_registered():
            self.tax_rate = Decimal("0.00")

        tax, cgst, sgst, igst = calculate_line_taxes(
            taxable, self.tax_rate, branch_state, customer_state
        )

        self.gross_amount = gross
        self.discount_amount = disc
        self.taxable_amount = taxable
        self.tax_amount = tax
        self.cgst_amount = cgst
        self.sgst_amount = sgst
        self.igst_amount = igst
        self.line_total = taxable + tax


class SalesOrder(BaseERPModel):
    """
    Sales Order confirming customer commitment to purchase.
    Matches frontend SalesOrder in src/data/sales.ts.
    """

    STATUS_CHOICES = [
        ("Confirmed", "Confirmed"),
        ("In production", "In production"),
        ("Ready to dispatch", "Ready to dispatch"),
        ("Delivered", "Delivered"),
        ("Invoiced", "Invoiced"),
        ("Cancelled", "Cancelled"),
    ]

    code = models.CharField(
        max_length=30,
        unique=True,
        blank=True,
        db_index=True,
        help_text="Unique SO number (e.g. SO-0001, SO-1190)",
    )
    customer = models.ForeignKey(
        "parties.Customer",
        on_delete=models.PROTECT,
        related_name="sales_orders",
        help_text="Purchasing customer",
    )
    quotation = models.ForeignKey(
        Quotation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sales_orders",
        help_text="Optional upstream quotation",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sales_orders",
    )
    order_date = models.DateField(help_text="Date order was placed")
    delivery_date = models.DateField(
        null=True, blank=True, help_text="Promised delivery date"
    )
    status = models.CharField(
        max_length=30, choices=STATUS_CHOICES, default="Confirmed", db_index=True
    )
    notes = models.TextField(blank=True)
    handover_doc = models.TextField(
        blank=True,
        default="",
        help_text="Rich-text design specs, production handover brief, and instructions",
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

    class Meta:
        ordering = ["-order_date", "-id"]
        verbose_name = "Sales Order"
        verbose_name_plural = "Sales Orders"

    def __str__(self):
        return f"{self.code} - {self.customer.name}"

    def recalculate_totals(self):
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


class SalesOrderLine(models.Model):
    """
    Individual item line in a Sales Order.
    """

    order = models.ForeignKey(
        SalesOrder, on_delete=models.CASCADE, related_name="lines"
    )
    item = models.ForeignKey(
        "catalog.Item",
        on_delete=models.PROTECT,
        related_name="so_lines",
    )
    description = models.CharField(max_length=255, blank=True)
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
        verbose_name = "Sales Order Line"
        verbose_name_plural = "Sales Order Lines"

    def compute_amounts(
        self, branch_state: str | None = None, customer_state: str | None = None
    ):
        gross = round(self.quantity * self.unit_price, 2)
        disc = round(gross * (self.discount_percentage / Decimal("100.00")), 2)
        taxable = gross - disc
        if not gst_registered():
            self.tax_rate = Decimal("0.00")

        tax, cgst, sgst, igst = calculate_line_taxes(
            taxable, self.tax_rate, branch_state, customer_state
        )

        self.gross_amount = gross
        self.discount_amount = disc
        self.taxable_amount = taxable
        self.tax_amount = tax
        self.cgst_amount = cgst
        self.sgst_amount = sgst
        self.igst_amount = igst
        self.line_total = taxable + tax


class SalesInvoice(BaseERPModel):
    """
    Sales Invoice raised to a customer.
    Decouples document lifecycle from payment collection status.
    Matches frontend Invoice interface in src/data/sales.ts.
    """

    STATUS_CHOICES = [
        ("Draft", "Draft"),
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
        help_text="Tax invoice number (e.g. INV-0001, INV-2640)",
    )
    customer = models.ForeignKey(
        "parties.Customer",
        on_delete=models.PROTECT,
        related_name="sales_invoices",
        help_text="Billed customer",
    )
    sales_order = models.ForeignKey(
        SalesOrder,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invoices",
        help_text="Optional upstream sales order",
    )
    quotation = models.ForeignKey(
        Quotation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invoices",
        help_text="Optional upstream quotation",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sales_invoices",
    )
    customer_po_ref = models.CharField(
        max_length=100,
        blank=True,
        help_text="Customer purchase order reference number",
    )
    invoice_date = models.DateField(help_text="Invoice tax date")
    due_date = models.DateField(null=True, blank=True, help_text="Payment due date")
    status = models.CharField(
        max_length=30, choices=STATUS_CHOICES, default="Pending", db_index=True
    )
    salesperson = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="managed_invoices",
    )
    notes = models.TextField(blank=True)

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
    received_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    balance_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    last_reminder_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text="Timestamp of the most recently dispatched payment reminder notification",
    )
    reminder_count = models.PositiveIntegerField(
        default=0,
        help_text="Number of payment reminders sent to the customer for this invoice",
    )
    is_non_gst = models.BooleanField(
        default=False,
        db_index=True,
        help_text="When True, this bill is excluded from GST returns, GST reports, and Normal Mode totals.",
    )
    # Delivery, dispatch & invoice presentation fields
    order_source = models.CharField(
        max_length=60,
        blank=True,
        help_text="How the order came (Phone, WhatsApp, Walk-in, Email, Quotation, PO)",
    )
    delivery_mode = models.CharField(
        max_length=60,
        blank=True,
        help_text="Delivery method (By Hand, Courier, Transport, Company Vehicle, Self Pickup)",
    )
    transporter = models.ForeignKey(
        "parties.Transporter",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sales_invoices",
        help_text="Optional linked transporter or courier agency",
    )
    transport_name = models.CharField(max_length=150, blank=True)
    vehicle_number = models.CharField(max_length=60, blank=True)
    delivery_person = models.CharField(max_length=150, blank=True)
    delivery_person_phone = models.CharField(max_length=30, blank=True)
    delivery_date = models.DateField(null=True, blank=True)
    delivery_location = models.CharField(max_length=255, blank=True)
    tracking_ref = models.CharField(max_length=120, blank=True)
    ship_to_address = models.TextField(blank=True)
    payment_mode = models.CharField(max_length=50, blank=True, default="Credit")
    extra_field_5 = models.CharField(max_length=150, blank=True)
    show_previous_balance = models.BooleanField(
        default=True,
        help_text="Whether Previous/Current balance & previous price hints are visible on bill/print",
    )
    previous_balance_snapshot = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Customer balance prior to this invoice for print/PDF display",
    )

    class Meta:
        ordering = ["-invoice_date", "-id"]
        verbose_name = "Sales Invoice"
        verbose_name_plural = "Sales Invoices"
        indexes = [
            models.Index(fields=["status", "-invoice_date"], name="idx_salesinv_status_date"),
            models.Index(fields=["balance_amount"], name="idx_salesinv_balance"),
            models.Index(fields=["is_non_gst", "-invoice_date"], name="idx_salesinv_nongst_date"),
        ]

    def __str__(self):
        return f"{self.code} - {self.customer.name} ({self.status})"

    def recalculate_totals(self):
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

        adjusted_credits = (
            self.credit_notes.filter(status="Adjusted").aggregate(
                t=models.Sum("adjusted_amount")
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
        self.balance_amount = max(
            Decimal("0.00"),
            self.total_amount - self.received_amount - adjusted_credits,
        )
        settled_total = self.received_amount + adjusted_credits
        if settled_total >= self.total_amount and self.total_amount > Decimal("0.00"):
            self.status = "Paid"
        elif self.received_amount > Decimal("0.00") or adjusted_credits > Decimal("0.00"):
            if self.status not in ["Cancelled"]:
                self.status = "Partial"
        else:
            if self.status not in ["Draft", "Overdue", "Cancelled"]:
                self.status = "Pending"


class SalesInvoiceLine(models.Model):
    """
    Individual item line in a Sales Invoice.
    """

    invoice = models.ForeignKey(
        SalesInvoice, on_delete=models.CASCADE, related_name="lines"
    )
    item = models.ForeignKey(
        "catalog.Item", on_delete=models.PROTECT, related_name="invoice_lines"
    )
    reserve_box = models.ForeignKey(
        "catalog.CustomerReserveStock",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invoice_lines",
        help_text="Optional customer reserve box to deduct instead of general warehouse stock",
    )
    description = models.CharField(max_length=255, blank=True)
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
        verbose_name = "Sales Invoice Line"
        verbose_name_plural = "Sales Invoice Lines"

    def compute_amounts(
        self, branch_state: str | None = None, customer_state: str | None = None
    ):
        gross = round(self.quantity * self.unit_price, 2)
        disc = round(gross * (self.discount_percentage / Decimal("100.00")), 2)
        taxable = gross - disc
        if not gst_registered():
            self.tax_rate = Decimal("0.00")

        tax, cgst, sgst, igst = calculate_line_taxes(
            taxable, self.tax_rate, branch_state, customer_state
        )

        self.gross_amount = gross
        self.discount_amount = disc
        self.taxable_amount = taxable
        self.tax_amount = tax
        self.cgst_amount = cgst
        self.sgst_amount = sgst
        self.igst_amount = igst
        self.line_total = taxable + tax


class SalesReturn(BaseERPModel):
    """
    Sales Return (Credit Note Request) raised against a Sales Invoice.
    Enforces strict returnable quantity validation.
    """

    STATUS_CHOICES = [
        ("Pending", "Pending"),
        ("Approved", "Approved"),
        ("Rejected", "Rejected"),
    ]

    code = models.CharField(
        max_length=30,
        unique=True,
        blank=True,
        db_index=True,
        help_text="Return identifier (e.g. SR-0001, SR-310)",
    )
    invoice = models.ForeignKey(
        SalesInvoice,
        on_delete=models.PROTECT,
        related_name="returns",
        help_text="Original invoice returned against",
    )
    return_date = models.DateField(help_text="Date return was initiated")
    reason = models.CharField(
        max_length=255, help_text="Reason for return or defect description"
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
        verbose_name = "Sales Return"
        verbose_name_plural = "Sales Returns"

    def __str__(self):
        return f"{self.code} against {self.invoice.code} ({self.status})"

    def recalculate_totals(self):
        self.total_amount = sum(
            (line.line_total for line in self.lines.all()), Decimal("0.00")
        )


class SalesReturnLine(models.Model):
    """
    Individual item line in a Sales Return.
    Must be validated against original Sales Invoice lines and remaining returnable quantity.
    """

    return_order = models.ForeignKey(
        SalesReturn, on_delete=models.CASCADE, related_name="lines"
    )
    item = models.ForeignKey(
        "catalog.Item", on_delete=models.PROTECT, related_name="sales_return_lines"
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
        verbose_name = "Sales Return Line"
        verbose_name_plural = "Sales Return Lines"

    def compute_amounts(self):
        taxable = round(self.quantity * self.unit_price, 2)
        if not gst_registered():
            self.tax_rate = Decimal("0.00")
        tax = round(taxable * (self.tax_rate / Decimal("100.00")), 2)
        self.tax_amount = tax
        self.line_total = taxable + tax


class CustomerPayment(BaseERPModel):
    """
    Payments received from customers against sales invoices.
    Matches frontend customerPayments contract in src/data/sales.ts.
    """

    MODE_CHOICES = [
        ("UPI", "UPI"),
        ("NEFT", "NEFT"),
        ("RTGS", "RTGS"),
        ("Cheque", "Cheque"),
        ("Cash", "Cash"),
    ]
    STATUS_CHOICES = [
        ("Cleared", "Cleared"),
        ("Pending", "Pending"),
        ("Bounced", "Bounced"),
    ]

    code = models.CharField(max_length=30, unique=True, db_index=True)
    customer = models.ForeignKey(
        "parties.Customer", on_delete=models.PROTECT, related_name="customer_payments"
    )
    invoice = models.ForeignKey(
        SalesInvoice, on_delete=models.SET_NULL, null=True, blank=True, related_name="payments"
    )
    payment_date = models.DateField(db_index=True)
    amount = models.DecimalField(
        max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    payment_mode = models.CharField(max_length=20, choices=MODE_CHOICES, default="UPI")
    bank_account = models.ForeignKey(
        "finance.BankAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="customer_payments",
    )
    reference_number = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="Cleared", db_index=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-payment_date", "-id"]
        verbose_name = "Customer Payment"
        verbose_name_plural = "Customer Payments"

    def __str__(self):
        return f"{self.code} - {self.customer.name} ({self.amount})"


class CreditNote(BaseERPModel):
    """
    Credit notes issued against sales returns or adjustments.
    Matches frontend creditNotes contract in src/data/sales.ts.
    """

    STATUS_CHOICES = [
        ("Adjusted", "Adjusted"),
        ("Pending", "Pending"),
        ("Refunded", "Refunded"),
    ]

    code = models.CharField(max_length=30, unique=True, db_index=True)
    customer = models.ForeignKey(
        "parties.Customer", on_delete=models.PROTECT, related_name="credit_notes"
    )
    invoice = models.ForeignKey(
        SalesInvoice, on_delete=models.SET_NULL, null=True, blank=True, related_name="credit_notes"
    )
    sales_return = models.ForeignKey(
        SalesReturn, on_delete=models.SET_NULL, null=True, blank=True, related_name="credit_notes"
    )
    note_date = models.DateField(db_index=True)
    amount = models.DecimalField(
        max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    adjusted_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="Pending", db_index=True)
    reason = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-note_date", "-id"]
        verbose_name = "Credit Note"
        verbose_name_plural = "Credit Notes"

    def __str__(self):
        return f"{self.code} - {self.customer.name} ({self.amount})"


class SalesAttachment(BaseERPModel):
    """
    Files, approvals, and order letters attached to sales records.
    Matches frontend attachments contract in src/data/sales.ts.
    """

    code = models.CharField(max_length=50, unique=True, db_index=True)
    name = models.CharField(max_length=255)
    file_type = models.CharField(max_length=20, default="PDF")
    file_size = models.CharField(max_length=50, default="1.2 MB")
    category = models.CharField(max_length=100, default="Order letter")
    customer = models.ForeignKey(
        "parties.Customer", on_delete=models.SET_NULL, null=True, blank=True, related_name="sales_attachments"
    )
    invoice = models.ForeignKey(
        SalesInvoice, on_delete=models.SET_NULL, null=True, blank=True, related_name="attachments"
    )
    quotation = models.ForeignKey(
        Quotation, on_delete=models.CASCADE, null=True, blank=True, related_name="attachments"
    )
    record_ref = models.CharField(max_length=50, blank=True)
    uploaded_by = models.CharField(max_length=150, default="Admin")

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Sales Attachment"
        verbose_name_plural = "Sales Attachments"

    def __str__(self):
        return f"{self.code} - {self.name}"


class Lead(BaseERPModel):
    """
    CRM Sales Lead representing institutional or commercial prospects across Kerala.
    Conforms to frontend Lead contract in src/data/sales.ts.
    """

    STAGE_CHOICES = [
        ("New", "New"),
        ("Contacted", "Contacted"),
        ("Follow-up", "Follow-up"),
        ("Quotation Sent", "Quotation Sent"),
        ("Negotiation", "Negotiation"),
        ("Converted", "Converted"),
        ("Lost", "Lost"),
    ]

    TYPE_CHOICES = [
        ("School", "School"),
        ("College", "College"),
        ("Institution", "Institution"),
        ("Business", "Business"),
        ("Distributor", "Distributor"),
        ("Individual", "Individual"),
    ]

    code = models.CharField(max_length=30, unique=True, db_index=True)
    name = models.CharField(max_length=200, help_text="Contact person name")
    org = models.CharField(max_length=255, help_text="Organisation name")
    lead_type = models.CharField(max_length=50, choices=TYPE_CHOICES, default="School")
    phone = models.CharField(max_length=50, blank=True)
    city = models.CharField(max_length=100, default="Kerala")
    value = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00"), help_text="Expected pipeline value"
    )
    stage = models.CharField(max_length=50, choices=STAGE_CHOICES, default="New", db_index=True)
    owner = models.CharField(max_length=150, default="Sales Team", help_text="Assigned staff owner")
    source = models.CharField(max_length=100, default="Phone enquiry")
    customer = models.ForeignKey(
        "parties.Customer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="converted_leads",
        help_text="Converted customer party if converted",
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "Lead"
        verbose_name_plural = "Leads"

    def __str__(self):
        return f"{self.code} - {self.org} ({self.stage})"


class SalesFollowUp(BaseERPModel):
    """
    CRM Follow-up task scheduled with customer or prospect.
    Conforms to frontend FollowUp contract in src/data/sales.ts.
    """

    STATUS_CHOICES = [
        ("Scheduled", "Scheduled"),
        ("Completed", "Completed"),
        ("Overdue", "Overdue"),
        ("Cancelled", "Cancelled"),
    ]

    TYPE_CHOICES = [
        ("Call", "Call"),
        ("Visit", "Visit"),
        ("WhatsApp", "WhatsApp"),
        ("Email", "Email"),
        ("Meeting", "Meeting"),
    ]

    code = models.CharField(max_length=30, unique=True, db_index=True)
    customer = models.CharField(max_length=255, help_text="Customer or Lead organisation name")
    lead = models.ForeignKey(
        Lead, on_delete=models.SET_NULL, null=True, blank=True, related_name="follow_ups"
    )
    contact = models.CharField(max_length=200, blank=True)
    contact_phone = models.CharField(max_length=30, blank=True, help_text="Contact phone number")
    scheduled_date = models.DateField(db_index=True)
    scheduled_time = models.TimeField(null=True, blank=True)
    quotation = models.ForeignKey(
        Quotation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="follow_ups",
    )
    reminder_sent = models.BooleanField(default=False, db_index=True)
    follow_up_type = models.CharField(max_length=50, choices=TYPE_CHOICES, default="Call")
    assigned = models.CharField(max_length=150, default="Sales Team")
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default="Scheduled", db_index=True)

    class Meta:
        ordering = ["-scheduled_date", "-id"]
        verbose_name = "Follow Up"
        verbose_name_plural = "Follow Ups"

    def is_due_now(self, now_dt=None) -> bool:
        """Return True when follow-up is Overdue or its scheduled date+time has arrived/passed."""
        if self.status == "Overdue":
            return True
        if self.status != "Scheduled" or not self.scheduled_date:
            return False
        from django.utils import timezone

        now_local = timezone.localtime(now_dt or timezone.now())
        today = now_local.date()
        if self.scheduled_date < today:
            return True
        if self.scheduled_date > today:
            return False
        if self.scheduled_time is None:
            return True
        return self.scheduled_time <= now_local.time()

    def __str__(self):
        return f"{self.code} - {self.customer} ({self.status})"

