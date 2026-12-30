"""
Catalog and Materials Master models for Zamirzac Solutions ERP.
Covers Category, Unit of Measure, Item, and Bill of Materials (BOM).
Conforms strictly to frontend contracts in src/data/ops.ts.
"""

from decimal import Decimal
from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from apps.common.models import BaseERPModel, TimeStampedModel


class Category(BaseERPModel):
    """
    Product and material classification category.
    Hierarchical: supports subcategories via parent foreign key.
    """

    name = models.CharField(max_length=100, unique=True, db_index=True)
    slug = models.SlugField(max_length=120, unique=True)
    description = models.TextField(blank=True)
    parent = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="subcategories",
        help_text="Optional parent category for hierarchical grouping",
    )

    class Meta:
        ordering = ["name"]
        verbose_name = "Product Category"
        verbose_name_plural = "Product Categories"

    def __str__(self):
        return self.name


class UnitOfMeasure(TimeStampedModel):
    """
    Standard units of measurement (Nos, Sheet, Roll, Set, Box, Kit, Job).
    """

    code = models.CharField(
        max_length=20, unique=True, help_text="Short unit symbol (e.g. Nos, Roll)"
    )
    name = models.CharField(
        max_length=50, help_text="Full unit description (e.g. Numbers, Roll of 100m)"
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["code"]
        verbose_name = "Unit of Measure"
        verbose_name_plural = "Units of Measure"

    def __str__(self):
        return f"{self.name} ({self.code})"


class ItemQuerySet(models.QuerySet):
    """Custom queryset for Item with optimized inventory annotations."""

    def with_stock_analytics(self):
        """
        Annotates items with total stock and latest movement timestamp via non-multiplying subqueries.
        Eliminates N+1 queries when serializing items.
        """
        from django.db.models import DateTimeField, DecimalField, OuterRef, Subquery, Sum, Value
        from django.db.models.functions import Coalesce

        WarehouseStock = self.model._meta.apps.get_model("catalog", "WarehouseStock")
        stock_sub = Subquery(
            WarehouseStock.objects.filter(item=OuterRef("pk"))
            .values("item")
            .annotate(total=Sum("quantity"))
            .values("total")[:1],
            output_field=DecimalField(max_digits=12, decimal_places=4),
        )
        movement_sub = Subquery(
            WarehouseStock.objects.filter(item=OuterRef("pk"), last_movement_at__isnull=False)
            .order_by("-last_movement_at")
            .values("last_movement_at")[:1],
            output_field=DateTimeField(),
        )
        return self.annotate(
            annotated_current_stock=Coalesce(
                stock_sub,
                Value(Decimal("0.0000"), output_field=DecimalField(max_digits=12, decimal_places=4)),
            ),
            annotated_last_movement_at=movement_sub,
        )


class Item(BaseERPModel):
    """
    Master entity for all inventory items, raw materials, finished goods, consumables, and services.
    Matches frontend Item interface in src/data/ops.ts.
    """

    objects = ItemQuerySet.as_manager()

    ITEM_TYPES = [
        ("Raw Material", "Raw Material"),
        ("Finished Good", "Finished Good"),
        ("Consumable", "Consumable"),
        ("Service", "Service"),
    ]

    TAX_SLABS = [
        (Decimal("0.00"), "0%"),
        (Decimal("5.00"), "5%"),
        (Decimal("12.00"), "12%"),
        (Decimal("18.00"), "18%"),
        (Decimal("28.00"), "28%"),
    ]

    STATUS_CHOICES = [
        ("Active", "Active"),
        ("Inactive", "Inactive"),
    ]

    code = models.CharField(
        max_length=30,
        unique=True,
        db_index=True,
        help_text="Unique SKU / Item Code (e.g. RM-PVC-A4, FG-IDC-PVC)",
    )
    name = models.CharField(
        max_length=200, db_index=True, help_text="Descriptive item name"
    )
    item_type = models.CharField(
        max_length=30, choices=ITEM_TYPES, default="Raw Material"
    )

    category = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        related_name="items",
        help_text="Classification category (protected from accidental deletion)",
    )
    uom = models.ForeignKey(
        UnitOfMeasure,
        on_delete=models.PROTECT,
        related_name="items",
        help_text="Standard unit of measurement",
    )

    purchase_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Standard purchase / acquisition cost in INR",
    )
    selling_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Default selling price in INR",
    )
    min_selling_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Floor price below which discounts cannot be offered",
    )

    default_tax_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("18.00"),
        choices=TAX_SLABS,
        help_text="Default GST slab rate percentage",
    )
    hsn_code = models.CharField(
        max_length=16,
        blank=True,
        default="",
        help_text="HSN code for goods (e.g. 3926) or SAC code for services (e.g. 9989)",
    )

    min_stock_alert = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Minimum reorder threshold triggering low stock alerts",
    )
    max_stock_level = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Maximum warehouse holding capacity",
    )
    aliases = models.TextField(
        blank=True,
        default="",
        help_text="Comma-separated alternate product names for search, AI extraction, and supplier matching",
    )
    auto_reorder_enabled = models.BooleanField(
        default=False,
        help_text="Trigger automatic low-stock purchase alerts when stock hits min_stock_alert",
    )
    reorder_quantity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Suggested reorder quantity when low stock alert triggers",
    )

    primary_supplier = models.ForeignKey(
        "parties.Supplier",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="supplied_items",
        help_text="Preferred supplier for procurement",
    )
    image = models.ImageField(
        upload_to="catalog/items/%Y/%m/",
        null=True,
        blank=True,
        help_text="Optional product or raw material image",
    )

    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="Active", db_index=True
    )

    def all_names(self) -> list[str]:
        """Return primary name plus all non-empty comma-separated aliases."""
        names = [self.name] if self.name else []
        if self.aliases:
            for part in str(self.aliases).split(","):
                clean = part.strip()
                if clean and clean.lower() not in {n.lower() for n in names}:
                    names.append(clean)
        return names

    class Meta:
        ordering = ["code"]
        verbose_name = "Item"
        verbose_name_plural = "Items"

    def __str__(self):
        return f"{self.name} ({self.code})"


class BillOfMaterials(BaseERPModel):
    """
    Bill of Materials (BOM) recipe defining raw material consumption
    for producing a Finished Good item.
    """

    STATUS_CHOICES = [
        ("Draft", "Draft"),
        ("Active", "Active"),
    ]

    code = models.CharField(
        max_length=30,
        unique=True,
        db_index=True,
        help_text="BOM identifier (e.g. BOM-01)",
    )
    finished_good = models.ForeignKey(
        Item,
        on_delete=models.PROTECT,
        related_name="boms",
        help_text="Finished good product manufactured by this recipe",
    )
    version = models.CharField(
        max_length=20, default="v1", help_text="Recipe revision (e.g. v1, v2)"
    )
    output_quantity = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("1.00"),
        validators=[MinValueValidator(Decimal("0.01"))],
        help_text="Units of finished good produced per batch",
    )
    labour_cost = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Direct labour cost per output unit in INR",
    )
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="Active", db_index=True
    )
    notes = models.TextField(
        blank=True, help_text="Production instructions / specifications"
    )

    class Meta:
        ordering = ["code"]
        unique_together = [("finished_good", "version")]
        verbose_name = "Bill of Materials"
        verbose_name_plural = "Bills of Materials"

    def __str__(self):
        return f"{self.code} - {self.finished_good.name} ({self.version})"


class BOMLine(models.Model):
    """
    Individual raw material or sub-assembly line item within a BOM recipe.
    """

    bom = models.ForeignKey(
        BillOfMaterials,
        on_delete=models.CASCADE,
        related_name="lines",
        help_text="Parent BOM recipe",
    )
    component_item = models.ForeignKey(
        Item,
        on_delete=models.PROTECT,
        related_name="used_in_boms",
        help_text="Raw material or sub-assembly consumed",
    )
    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
        help_text="Quantity consumed per BOM output quantity",
    )
    wastage_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Expected process scrap/wastage percentage",
    )
    notes = models.CharField(max_length=255, blank=True, help_text="Line instructions")

    class Meta:
        ordering = ["id"]
        verbose_name = "BOM Component Line"
        verbose_name_plural = "BOM Component Lines"

    def __str__(self):
        return f"{self.component_item.code} ({self.quantity} + {self.wastage_percentage}% waste)"


class StockMovement(TimeStampedModel):
    """
    Authoritative, immutable transaction ledger of all inventory movements.
    Every physical or audit change to stock in a warehouse must be recorded as an atomic movement.
    """

    MOVEMENT_TYPES = [
        ("Purchase Receipt", "Purchase Receipt"),
        ("Purchase Return", "Purchase Return"),
        ("Sales Dispatch", "Sales Dispatch"),
        ("Sales Return", "Sales Return"),
        ("Production Issue", "Production Issue"),
        ("Production Receipt", "Production Receipt"),
        ("Stock Adjustment", "Stock Adjustment"),
        ("Transfer In", "Transfer In"),
        ("Transfer Out", "Transfer Out"),
        ("Loan Out", "Loan Out"),
        ("Loan In", "Loan In"),
        ("Loan Return", "Loan Return"),
    ]

    DIRECTIONS = [
        ("IN", "IN"),
        ("OUT", "OUT"),
    ]

    item = models.ForeignKey(
        Item,
        on_delete=models.PROTECT,
        related_name="stock_movements",
        help_text="Stocked catalog item",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.PROTECT,
        related_name="stock_movements",
        help_text="Warehouse or facility branch",
    )
    movement_type = models.CharField(
        max_length=30, choices=MOVEMENT_TYPES, db_index=True
    )
    direction = models.CharField(
        max_length=5, choices=DIRECTIONS, db_index=True
    )
    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
        help_text="Strictly positive movement quantity",
    )
    unit_cost = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Cost per unit at the time of movement",
    )
    reference_document = models.CharField(
        max_length=60,
        blank=True,
        db_index=True,
        help_text="Source document code (e.g. PRD-0001, GRN-0001, ADJ-0001)",
    )
    notes = models.TextField(blank=True, help_text="Audit remarks or reason")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="stock_movements",
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "Stock Movement"
        verbose_name_plural = "Stock Movements"
        indexes = [
            models.Index(fields=["item", "branch"]),
            models.Index(fields=["reference_document", "movement_type"]),
            models.Index(fields=["created_at"]),
        ]

    def __str__(self):
        return f"{self.movement_type} {self.direction} {self.quantity} {self.item.code} @ {self.branch.code} ({self.reference_document})"


class WarehouseStock(TimeStampedModel):
    """
    Authoritative on-hand stock balance per item per warehouse branch.
    Updated transactionally via select_for_update alongside StockMovement records.
    """

    item = models.ForeignKey(
        Item,
        on_delete=models.PROTECT,
        related_name="warehouse_stocks",
        help_text="Stocked catalog item",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.PROTECT,
        related_name="warehouse_stocks",
        help_text="Warehouse or facility branch",
    )
    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0.0000"))],
        help_text="Current verified on-hand stock balance",
    )
    last_movement_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["item__code", "branch__code"]
        unique_together = [("item", "branch")]
        verbose_name = "Warehouse Stock"
        verbose_name_plural = "Warehouse Stocks"
        indexes = [
            models.Index(fields=["branch", "quantity"]),
        ]

    def __str__(self):
        return f"{self.item.code} @ {self.branch.code}: {self.quantity}"


class StockTransfer(BaseERPModel):
    """
    Inter-branch stock transfer and external company stock loan/returnable challan document.
    Executes atomic stock movements with optional loan challan bill metadata.
    """

    TRANSFER_TYPES = [
        ("Internal", "Internal"),
        ("Loan Out", "Loan Out"),
        ("Loan In", "Loan In"),
        ("Loan Return", "Loan Return"),
    ]

    TRANSFER_STATUSES = [
        ("Draft", "Draft"),
        ("In Transit", "In Transit"),
        ("Completed", "Completed"),
        ("Cancelled", "Cancelled"),
    ]

    code = models.CharField(
        max_length=40,
        unique=True,
        db_index=True,
        help_text="Unique transfer reference, e.g. TRF-2026-0001",
    )
    transfer_type = models.CharField(
        max_length=20,
        choices=TRANSFER_TYPES,
        default="Internal",
        db_index=True,
    )
    item = models.ForeignKey(
        Item,
        on_delete=models.PROTECT,
        related_name="transfers",
        help_text="Item transferred",
    )
    from_branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="transfers_out",
        help_text="Source warehouse",
    )
    to_branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="transfers_in",
        help_text="Destination warehouse",
    )
    party_name = models.CharField(
        max_length=200,
        blank=True,
        help_text="External company / party name for loan or returnable challans",
    )
    party_phone = models.CharField(max_length=30, blank=True)
    contact_person = models.CharField(
        max_length=150,
        blank=True,
        help_text="Person responsible for transfer / external company loan",
    )
    loan_reason = models.CharField(
        max_length=255,
        blank=True,
        help_text="Purpose or reason for transfer / loan",
    )
    party_gstin = models.CharField(max_length=15, blank=True)
    party_address = models.TextField(blank=True)
    expected_return_date = models.DateField(null=True, blank=True)
    unit_value = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Declared unit value for loan challan/bill",
    )
    returned_quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0.0000"))],
    )
    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
        help_text="Quantity to transfer",
    )
    transfer_date = models.DateField(
        default=timezone.localdate,
        help_text="Date transfer or loan was initiated",
    )
    status = models.CharField(
        max_length=20,
        choices=TRANSFER_STATUSES,
        default="Completed",
        db_index=True,
    )
    notes = models.CharField(max_length=255, blank=True, help_text="Transfer remarks")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_stock_transfers",
    )

    class Meta:
        ordering = ["-id"]
        verbose_name = "Stock Transfer"
        verbose_name_plural = "Stock Transfers"

    def __str__(self):
        src = self.from_branch.code if self.from_branch else (self.party_name or "External")
        dst = self.to_branch.code if self.to_branch else (self.party_name or "External")
        return f"{self.code} ({self.transfer_type}): {self.quantity} of {self.item.code} from {src} to {dst} ({self.status})"


class CustomerReserveStock(BaseERPModel):
    """
    Tracks customer-owned extra/buffer stock held in physical store boxes or racks
    (e.g. 1100 college ID cards produced, 1000 delivered, 100 stored in Rack A2 Box #14
    for future replacement/late-admission issue without polluting general inventory).
    """

    STATUS_CHOICES = [
        ("Stored", "Stored"),
        ("Partially Issued", "Partially Issued"),
        ("Exhausted", "Exhausted"),
    ]

    code = models.CharField(max_length=30, unique=True, blank=True, db_index=True)
    customer = models.ForeignKey(
        "parties.Customer",
        on_delete=models.PROTECT,
        related_name="reserve_stocks",
    )
    item = models.ForeignKey(
        Item,
        on_delete=models.PROTECT,
        related_name="reserve_stocks",
    )
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.PROTECT,
        related_name="reserve_stocks",
    )
    sales_order = models.ForeignKey(
        "sales.SalesOrder",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reserve_stocks",
    )
    production_order = models.ForeignKey(
        "manufacturing.ProductionOrder",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reserve_stocks",
    )
    storage_location = models.CharField(
        max_length=120,
        db_index=True,
        help_text="Physical box, rack, or shelf identifier (e.g. Rack A2 · Box #14)",
    )
    initial_quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
    )
    issued_quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0.0000"))],
    )
    remaining_quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        default=Decimal("0.0000"),
        validators=[MinValueValidator(Decimal("0.0000"))],
    )
    status = models.CharField(
        max_length=30,
        choices=STATUS_CHOICES,
        default="Stored",
        db_index=True,
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-id"]
        verbose_name = "Customer Reserve Stock"
        verbose_name_plural = "Customer Reserve Stocks"

    def __str__(self):
        return f"{self.code} · {self.customer.name} ({self.remaining_quantity}/{self.initial_quantity} @ {self.storage_location})"

    def recompute_status(self):
        if self.remaining_quantity <= Decimal("0.0000"):
            self.status = "Exhausted"
        elif self.issued_quantity > Decimal("0.0000"):
            self.status = "Partially Issued"
        else:
            self.status = "Stored"


class CustomerReserveMovement(TimeStampedModel):
    """Immutable movement ledger for every customer reserve box store/issue/return."""

    MOVEMENT_TYPES = [
        ("Store In", "Store In"),
        ("Issue to Customer", "Issue to Customer"),
        ("Return to Box", "Return to Box"),
        ("Write-off", "Write-off"),
    ]

    reserve = models.ForeignKey(
        CustomerReserveStock,
        on_delete=models.CASCADE,
        related_name="movements",
    )
    movement_type = models.CharField(max_length=30, choices=MOVEMENT_TYPES)
    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        validators=[MinValueValidator(Decimal("0.0001"))],
    )
    balance_after = models.DecimalField(max_digits=12, decimal_places=4)
    handover_to = models.CharField(max_length=150, blank=True)
    reference = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reserve_movements",
    )
    created_by_name = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "Customer Reserve Movement"
        verbose_name_plural = "Customer Reserve Movements"

    def __str__(self):
        return f"{self.reserve.code} {self.movement_type}: {self.quantity} (bal {self.balance_after})"

