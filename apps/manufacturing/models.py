"""
Manufacturing and Production models for Zamirzac Solutions ERP.
Covers Production Orders, BOM Snapshots, Batch Numbering, and Production Lines.
Conforms to src/data/ops.ts and src/components/ops/manufacturing-sections.tsx.
"""

from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction

from apps.common.models import BaseERPModel


class ManufacturingSequence(models.Model):
    """
    Atomic sequence tracker for concurrent-safe generation of production order codes
    and batch numbers.
    """

    prefix = models.CharField(max_length=30, unique=True, db_index=True)
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "Manufacturing Document Sequence"
        verbose_name_plural = "Manufacturing Document Sequences"

    @classmethod
    def next_code(cls, prefix: str = "PRD") -> str:
        """
        Generates the next sequential order code safely using select_for_update() row locking.
        Example: PRD-0001
        """
        with transaction.atomic():
            seq, _ = cls.objects.select_for_update().get_or_create(prefix=prefix)
            seq.last_number += 1
            seq.save(update_fields=["last_number"])
            return f"{prefix}-{seq.last_number:04d}"

    @classmethod
    def next_batch(cls, date_str: str) -> str:
        """
        Generates the next sequential batch number for a given YYMMDD date safely.
        Example: B260929-01
        """
        prefix = f"BATCH-{date_str}"
        with transaction.atomic():
            seq, _ = cls.objects.select_for_update().get_or_create(prefix=prefix)
            seq.last_number += 1
            seq.save(update_fields=["last_number"])
            return f"B{date_str}-{seq.last_number:02d}"


class ProductionOrder(BaseERPModel):
    """
    Production order tracking the manufacturing of a Finished Good item against a BOM recipe.
    Snapshots BOM requirements at creation so subsequent recipe updates do not mutate active orders.
    """

    STATUS_CHOICES = [
        ("Draft", "Draft"),
        ("Planned", "Planned"),
        ("In Production", "In Production"),
        ("Completed", "Completed"),
        ("Cancelled", "Cancelled"),
    ]

    code = models.CharField(
        max_length=30,
        unique=True,
        blank=True,
        db_index=True,
        help_text="Unique production order number (e.g. PRD-0001, PRD-0460)",
    )
    product = models.ForeignKey(
        "catalog.Item",
        on_delete=models.PROTECT,
        related_name="production_orders",
        help_text="Finished Good item to manufacture",
    )
    bom = models.ForeignKey(
        "catalog.BillOfMaterials",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="production_orders",
        help_text="Source BOM recipe referenced for material snapshot",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="production_orders",
        help_text="Manufacturing branch / plant facility",
    )
    planned_quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
        help_text="Target production output quantity",
    )
    produced_quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0.0000"))],
        help_text="Actual finished units produced upon completion",
    )
    wastage_quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0.0000"))],
        help_text="Actual finished scrap / rejects count",
    )
    order_date = models.DateField(
        help_text="Scheduled or initiated production date",
    )
    batch_number = models.CharField(
        max_length=50,
        unique=True,
        blank=True,
        db_index=True,
        help_text="Lot/batch number (e.g. B260929-01)",
    )
    customer = models.ForeignKey(
        "parties.Customer",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="production_orders",
        help_text="Target customer if made-to-order, or null for stock replenishment",
    )
    sales_order = models.ForeignKey(
        "sales.SalesOrder",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="production_orders",
        help_text="Optional upstream Sales Order linked to this production run",
    )
    purpose_notes = models.CharField(
        max_length=255,
        blank=True,
        default="Stock replenishment",
        help_text="Order purpose description (e.g. Stock replenishment or customer project)",
    )
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_production_orders",
        help_text="Supervisor or production technician responsible for the run",
    )
    status = models.CharField(
        max_length=30,
        choices=STATUS_CHOICES,
        default="Draft",
        db_index=True,
        help_text="Current lifecycle stage of the production run",
    )
    notes = models.TextField(
        blank=True,
        help_text="Artwork instructions, machine specifications, or run notes",
    )
    handover_doc = models.TextField(
        blank=True,
        default="",
        help_text="Rich-text design-to-production handover specification and instructions",
    )

    class Meta:
        ordering = ["-order_date", "-id"]
        verbose_name = "Production Order"
        verbose_name_plural = "Production Orders"

    def __str__(self):
        return f"{self.code} - {self.product.name} ({self.status})"

    def clean(self):
        super().clean()
        if self.product and self.product.item_type != "Finished Good":
            raise ValidationError(
                {
                    "product": f"Item '{self.product.name}' is of type '{self.product.item_type}'. Only 'Finished Good' items can be manufactured."
                }
            )


class ProductionOrderLine(models.Model):
    """
    Snapshotted component requirement for a production order.
    Tracks planned consumption calculated from BOM and actual consumption recorded at completion.
    """

    production_order = models.ForeignKey(
        ProductionOrder,
        on_delete=models.CASCADE,
        related_name="lines",
        help_text="Parent production order",
    )
    item = models.ForeignKey(
        "catalog.Item",
        on_delete=models.PROTECT,
        related_name="production_order_lines",
        help_text="Raw material, consumable, or sub-assembly component",
    )
    planned_quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
        help_text="Planned component quantity required based on BOM recipe snapshot",
    )
    actual_quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0.0000"))],
        help_text="Actual component quantity consumed during manufacturing",
    )
    wastage_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Expected scrap / process wastage percentage from BOM",
    )
    notes = models.CharField(
        max_length=255,
        blank=True,
        help_text="Component handling instructions or notes",
    )

    class Meta:
        ordering = ["id"]
        verbose_name = "Production Order Line"
        verbose_name_plural = "Production Order Lines"

    def __str__(self):
        return f"{self.item.code}: planned={self.planned_quantity}, actual={self.actual_quantity}"

    def clean(self):
        super().clean()
        if self.item:
            if self.item.item_type == "Service":
                raise ValidationError(
                    {
                        "item": f"Service item '{self.item.name}' cannot be used as a material component."
                    }
                )
            if self.production_order and self.item == self.production_order.product:
                raise ValidationError(
                    {
                        "item": "Component item cannot be identical to the finished good product."
                    }
                )
