"""
Serializers for Category, Unit of Measure, Item, and Bill of Materials (BOM).
Conforms strictly to frontend contracts in src/data/ops.ts.
"""

from decimal import Decimal
from django.utils import timezone
from rest_framework import serializers
from apps.catalog.models import (
    BillOfMaterials,
    BOMLine,
    Category,
    CustomerReserveMovement,
    CustomerReserveStock,
    Item,
    StockMovement,
    StockTransfer,
    UnitOfMeasure,
    WarehouseStock,
)
from apps.catalog.services import record_stock_movement
from apps.core.models import Branch


class CategorySerializer(serializers.ModelSerializer):
    """Serializes product and material categories."""

    class Meta:
        model = Category
        fields = [
            "id",
            "name",
            "slug",
            "description",
            "parent",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class UnitOfMeasureSerializer(serializers.ModelSerializer):
    """Serializes units of measurement."""

    class Meta:
        model = UnitOfMeasure
        fields = [
            "id",
            "code",
            "name",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]


class ItemSerializer(serializers.ModelSerializer):
    """
    Serializes catalog items (Raw Materials, Finished Goods, Consumables, Services).
    Includes nested category and UOM summary strings.
    """

    category_name = serializers.CharField(source="category.name", read_only=True)
    uom_code = serializers.CharField(source="uom.code", read_only=True)
    supplier_name = serializers.CharField(
        source="primary_supplier.name", read_only=True
    )
    current_stock = serializers.SerializerMethodField()
    last_movement_at = serializers.SerializerMethodField()
    used_in = serializers.SerializerMethodField()
    opening_stock = serializers.DecimalField(
        max_digits=12, decimal_places=4, required=False, write_only=True
    )
    opening_branch = serializers.CharField(
        required=False, allow_blank=True, write_only=True
    )

    class Meta:
        model = Item
        fields = [
            "id",
            "uuid",
            "code",
            "name",
            "item_type",
            "category",
            "category_name",
            "uom",
            "uom_code",
            "purchase_price",
            "selling_price",
            "min_selling_price",
            "default_tax_rate",
            "hsn_code",
            "min_stock_alert",
            "max_stock_level",
            "aliases",
            "auto_reorder_enabled",
            "reorder_quantity",
            "primary_supplier",
            "supplier_name",
            "image",
            "opening_stock",
            "opening_branch",
            "status",
            "is_active",
            "current_stock",
            "last_movement_at",
            "used_in",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "current_stock",
            "last_movement_at",
            "used_in",
            "created_at",
            "updated_at",
        ]

    def get_current_stock(self, obj):
        if hasattr(obj, "annotated_current_stock") and obj.annotated_current_stock is not None:
            return float(obj.annotated_current_stock)
        from django.db.models import Sum
        val = obj.warehouse_stocks.aggregate(total=Sum("quantity"))["total"]
        return float(val) if val is not None else 0.0

    def get_last_movement_at(self, obj):
        if hasattr(obj, "annotated_last_movement_at"):
            latest_dt = obj.annotated_last_movement_at
            return latest_dt.isoformat() if latest_dt else None
        latest = obj.warehouse_stocks.filter(last_movement_at__isnull=False).order_by("-last_movement_at").first()
        return latest.last_movement_at.isoformat() if (latest and latest.last_movement_at) else None

    def get_used_in(self, obj):
        if hasattr(obj, "_prefetched_objects_cache") and "used_in_boms" in obj._prefetched_objects_cache:
            usages = obj.used_in_boms.all()
        else:
            usages = obj.used_in_boms.select_related("bom__finished_good").all()
        return [usage.bom.finished_good.name for usage in usages if usage.bom and usage.bom.is_active]

    default_tax_rate = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        required=False,
    )

    def validate_code(self, value):
        return value.strip().upper()

    def validate_default_tax_rate(self, value):
        if value is not None:
            quantized = value.quantize(Decimal("0.01"))
            valid_slabs = [slab[0] for slab in Item.TAX_SLABS]
            if quantized not in valid_slabs:
                valid_str = ", ".join(f"{int(s)}%" for s in valid_slabs)
                raise serializers.ValidationError(
                    f"Invalid tax rate. Allowed rates are: {valid_str}"
                )
            return quantized
        return value

    def create(self, validated_data):
        from django.db import transaction

        opening_stock = validated_data.pop("opening_stock", None)
        opening_branch_val = validated_data.pop("opening_branch", None)
        with transaction.atomic():
            item = super().create(validated_data)
            if opening_stock and opening_stock > Decimal("0"):
                branch = None
                if opening_branch_val:
                    if str(opening_branch_val).isdigit():
                        branch = Branch.objects.filter(pk=int(opening_branch_val)).first()
                    else:
                        branch = (
                            Branch.objects.filter(code__iexact=str(opening_branch_val).strip()).first()
                            or Branch.objects.filter(name__iexact=str(opening_branch_val).strip()).first()
                        )
                if not branch:
                    branch = Branch.objects.filter(is_active=True).order_by("id").first()
                if branch:
                    request = self.context.get("request")
                    user = getattr(request, "user", None) if request else None
                    record_stock_movement(
                        item=item,
                        branch=branch,
                        movement_type="Stock Adjustment",
                        direction="IN",
                        quantity=opening_stock,
                        unit_cost=item.purchase_price or Decimal("0.00"),
                        reference_document=f"OPEN-{item.code}",
                        notes="Opening stock on item creation",
                        user=user if user and getattr(user, "is_authenticated", False) else None,
                        check_duplicate=False,
                        allow_negative=False,
                    )
            return item


class BOMLineSerializer(serializers.ModelSerializer):
    """Serializes individual component lines in a BOM recipe."""

    component_code = serializers.CharField(source="component_item.code", read_only=True)
    component_name = serializers.CharField(source="component_item.name", read_only=True)

    class Meta:
        model = BOMLine
        fields = [
            "id",
            "component_item",
            "component_code",
            "component_name",
            "quantity",
            "wastage_percentage",
            "notes",
        ]


class BillOfMaterialsSerializer(serializers.ModelSerializer):
    """
    Serializes BOM recipes and supports nested writable component lines.
    """

    finished_good_code = serializers.CharField(
        source="finished_good.code", read_only=True
    )
    finished_good_name = serializers.CharField(
        source="finished_good.name", read_only=True
    )
    code = serializers.CharField(required=False, allow_blank=True)
    lines = BOMLineSerializer(many=True, required=False)

    class Meta:
        model = BillOfMaterials
        fields = [
            "id",
            "uuid",
            "code",
            "finished_good",
            "finished_good_code",
            "finished_good_name",
            "version",
            "output_quantity",
            "labour_cost",
            "status",
            "notes",
            "lines",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]

    def validate_code(self, value):
        if value:
            return value.strip().upper()
        return value

    def create(self, validated_data):
        lines_data = validated_data.pop("lines", [])
        code = validated_data.get("code")
        if not code:
            count = BillOfMaterials.objects.count() + 1
            code = f"BOM-{count:02d}"
            while BillOfMaterials.objects.filter(code=code).exists():
                count += 1
                code = f"BOM-{count:02d}"
            validated_data["code"] = code
        bom = BillOfMaterials.objects.create(**validated_data)
        for line_data in lines_data:
            BOMLine.objects.create(bom=bom, **line_data)
        return bom

    def update(self, instance, validated_data):
        lines_data = validated_data.pop("lines", None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if lines_data is not None:
            instance.lines.all().delete()
            for line_data in lines_data:
                BOMLine.objects.create(bom=instance, **line_data)

        return instance


class WarehouseStockSerializer(serializers.ModelSerializer):
    """
    Serializes on-hand warehouse stock balances.
    Includes item and branch details for clean frontend display.
    """

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    item_type = serializers.CharField(source="item.item_type", read_only=True)
    category_name = serializers.CharField(source="item.category.name", read_only=True)
    uom_code = serializers.CharField(source="item.uom.code", read_only=True)
    purchase_price = serializers.DecimalField(
        source="item.purchase_price", max_digits=12, decimal_places=2, read_only=True
    )
    branch_code = serializers.CharField(source="branch.code", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)

    class Meta:
        model = WarehouseStock
        fields = [
            "id",
            "item",
            "item_code",
            "item_name",
            "item_type",
            "category_name",
            "uom_code",
            "purchase_price",
            "branch",
            "branch_code",
            "branch_name",
            "quantity",
            "last_movement_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "quantity",
            "last_movement_at",
            "created_at",
            "updated_at",
        ]


class StockMovementSerializer(serializers.ModelSerializer):
    """
    Read serializer for immutable stock ledger entries.
    Computes signed quantity for straightforward ledger rendering.
    """

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    uom_code = serializers.CharField(source="item.uom.code", read_only=True)
    branch_code = serializers.CharField(source="branch.code", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    created_by_name = serializers.CharField(
        source="created_by.get_full_name", read_only=True, default=""
    )
    signed_quantity = serializers.SerializerMethodField()

    class Meta:
        model = StockMovement
        fields = [
            "id",
            "item",
            "item_code",
            "item_name",
            "uom_code",
            "branch",
            "branch_code",
            "branch_name",
            "movement_type",
            "direction",
            "quantity",
            "signed_quantity",
            "unit_cost",
            "reference_document",
            "notes",
            "created_by",
            "created_by_name",
            "created_at",
        ]
        read_only_fields = fields

    def get_signed_quantity(self, obj) -> str:
        prefix = "+" if obj.direction == "IN" else "-"
        return f"{prefix}{obj.quantity}"


class StockMovementCreateSerializer(serializers.Serializer):
    """
    Serializer for posting approved stock movements / adjustments.
    Supports either explicit positive quantity + direction or signed change_quantity.
    Lookup supports both primary key ID and code strings.
    """

    item = serializers.CharField(required=True)
    branch = serializers.CharField(required=True)
    movement_type = serializers.ChoiceField(
        choices=[t[0] for t in StockMovement.MOVEMENT_TYPES],
        default="Stock Adjustment",
    )
    direction = serializers.ChoiceField(
        choices=["IN", "OUT"], required=False, allow_null=True
    )
    quantity = serializers.DecimalField(
        max_digits=12,
        decimal_places=4,
        required=False,
        min_value=Decimal("0.0001"),
    )
    change_quantity = serializers.DecimalField(
        max_digits=12,
        decimal_places=4,
        required=False,
        help_text="Signed adjustment delta (positive for IN, negative for OUT)",
    )
    unit_cost = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        min_value=Decimal("0.00"),
    )
    reference_document = serializers.CharField(
        max_length=60, required=False, allow_blank=True, default=""
    )
    notes = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        # Resolve item
        item_raw = attrs.get("item")
        if str(item_raw).isdigit():
            item_obj = Item.objects.filter(pk=int(item_raw)).first()
        else:
            item_obj = Item.objects.filter(code__iexact=str(item_raw).strip()).first()
        if not item_obj:
            raise serializers.ValidationError({"item": f"Item '{item_raw}' not found."})

        # Resolve branch
        branch_raw = attrs.get("branch")
        if str(branch_raw).isdigit():
            branch_obj = Branch.objects.filter(pk=int(branch_raw)).first()
        else:
            branch_obj = Branch.objects.filter(code__iexact=str(branch_raw).strip()).first()
            if not branch_obj:
                branch_obj = Branch.objects.filter(name__iexact=str(branch_raw).strip()).first()
        if not branch_obj:
            raise serializers.ValidationError({"branch": f"Branch/warehouse '{branch_raw}' not found."})

        # Determine quantity and direction
        change_qty = attrs.get("change_quantity")
        qty = attrs.get("quantity")
        direction = attrs.get("direction")

        if change_qty is not None:
            if change_qty == Decimal("0"):
                raise serializers.ValidationError(
                    {"change_quantity": "Change quantity cannot be zero."}
                )
            if change_qty > Decimal("0"):
                direction = "IN"
                qty = change_qty
            else:
                direction = "OUT"
                qty = abs(change_qty)
        else:
            if not qty or qty <= Decimal("0"):
                raise serializers.ValidationError(
                    {"quantity": "A positive quantity is required."}
                )
            if not direction:
                raise serializers.ValidationError(
                    {"direction": "Direction ('IN' or 'OUT') is required when change_quantity is not provided."}
                )

        attrs["resolved_item"] = item_obj
        attrs["resolved_branch"] = branch_obj
        attrs["resolved_quantity"] = qty
        attrs["resolved_direction"] = direction.upper()
        return attrs

    def create(self, validated_data):
        user = self.context.get("request").user if self.context.get("request") else None
        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            return record_stock_movement(
                item=validated_data["resolved_item"],
                branch=validated_data["resolved_branch"],
                movement_type=validated_data.get("movement_type", "Stock Adjustment"),
                direction=validated_data["resolved_direction"],
                quantity=validated_data["resolved_quantity"],
                unit_cost=validated_data.get("unit_cost", Decimal("0.00")),
                reference_document=validated_data.get("reference_document", ""),
                notes=validated_data.get("notes", ""),
                user=user,
                check_duplicate=True,
                allow_negative=False,
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"detail": str(exc.message if hasattr(exc, "message") else exc)})


class CustomerReserveMovementSerializer(serializers.ModelSerializer):
    """Serializes immutable movements for customer-reserved store boxes."""

    class Meta:
        model = CustomerReserveMovement
        fields = [
            "id",
            "movement_type",
            "quantity",
            "balance_after",
            "handover_to",
            "reference",
            "notes",
            "created_by",
            "created_by_name",
            "created_at",
        ]
        read_only_fields = fields


class CustomerReserveStockSerializer(serializers.ModelSerializer):
    """Serializes customer extra/buffer stock boxes with location & live remaining balance."""

    customer_name = serializers.CharField(source="customer.name", read_only=True)
    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    uom_code = serializers.CharField(source="item.uom.code", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    sales_order_code = serializers.CharField(source="sales_order.code", read_only=True)
    production_order_code = serializers.CharField(source="production_order.code", read_only=True)
    movements = CustomerReserveMovementSerializer(many=True, read_only=True)

    class Meta:
        model = CustomerReserveStock
        fields = [
            "id",
            "uuid",
            "code",
            "customer",
            "customer_name",
            "item",
            "item_code",
            "item_name",
            "uom_code",
            "branch",
            "branch_name",
            "sales_order",
            "sales_order_code",
            "production_order",
            "production_order_code",
            "storage_location",
            "initial_quantity",
            "issued_quantity",
            "remaining_quantity",
            "status",
            "notes",
            "movements",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "issued_quantity",
            "remaining_quantity",
            "status",
            "movements",
            "created_at",
            "updated_at",
        ]

    def create(self, validated_data):
        from django.db import transaction
        from apps.finance.models import FinanceSequence

        request = self.context.get("request")
        user = request.user if request and getattr(request, "user", None) and request.user.is_authenticated else None

        if not validated_data.get("code"):
            validated_data["code"] = FinanceSequence.next_code("RES")

        qty = validated_data["initial_quantity"]
        validated_data["issued_quantity"] = Decimal("0.0000")
        validated_data["remaining_quantity"] = qty
        validated_data["status"] = "Stored"

        with transaction.atomic():
            reserve = CustomerReserveStock.objects.create(**validated_data)
            CustomerReserveMovement.objects.create(
                reserve=reserve,
                movement_type="Store In",
                quantity=qty,
                balance_after=qty,
                reference=reserve.sales_order.code if reserve.sales_order else (reserve.production_order.code if reserve.production_order else ""),
                notes=f"Stored at {reserve.storage_location}. {reserve.notes}".strip(),
                created_by=user,
                created_by_name=getattr(user, "name", "") or "System",
            )
            return reserve


class StockTransferSerializer(serializers.ModelSerializer):
    """
    Serializes inter-warehouse Stock Transfers and external company Loan/Returnable Challans.
    Coordinates atomic ledger entries.
    """

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    from_branch_code = serializers.CharField(source="from_branch.code", read_only=True, default="")
    from_branch_name = serializers.CharField(source="from_branch.name", read_only=True, default="")
    to_branch_code = serializers.CharField(source="to_branch.code", read_only=True, default="")
    to_branch_name = serializers.CharField(source="to_branch.name", read_only=True, default="")
    uom_code = serializers.CharField(source="item.uom.code", read_only=True)
    created_by_name = serializers.CharField(source="created_by.name", read_only=True, default="")
    total_value = serializers.SerializerMethodField()
    remaining_return_quantity = serializers.SerializerMethodField()
    is_overdue = serializers.SerializerMethodField()
    overdue_days = serializers.SerializerMethodField()

    # Input helpers
    item = serializers.CharField(write_only=True, required=False)
    from_branch = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True)
    to_branch = serializers.CharField(write_only=True, required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = StockTransfer
        fields = [
            "id",
            "code",
            "transfer_type",
            "item",
            "item_code",
            "item_name",
            "uom_code",
            "from_branch",
            "from_branch_code",
            "from_branch_name",
            "to_branch",
            "to_branch_code",
            "to_branch_name",
            "party_name",
            "party_phone",
            "contact_person",
            "loan_reason",
            "party_gstin",
            "party_address",
            "expected_return_date",
            "unit_value",
            "total_value",
            "returned_quantity",
            "remaining_return_quantity",
            "is_overdue",
            "overdue_days",
            "quantity",
            "transfer_date",
            "status",
            "notes",
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "code",
            "status",
            "created_at",
            "updated_at",
        ]

    def get_total_value(self, obj):
        return float((obj.quantity or Decimal("0")) * (obj.unit_value or Decimal("0.00")))

    def get_remaining_return_quantity(self, obj):
        if obj.transfer_type not in ("Loan Out", "Loan In"):
            return 0.0
        rem = (obj.quantity or Decimal("0")) - (obj.returned_quantity or Decimal("0"))
        return float(max(Decimal("0"), rem))

    def get_is_overdue(self, obj):
        from django.utils import timezone

        if obj.transfer_type not in ("Loan Out", "Loan In") or not obj.expected_return_date:
            return False
        rem = (obj.quantity or Decimal("0")) - (obj.returned_quantity or Decimal("0"))
        return rem > Decimal("0") and obj.expected_return_date <= timezone.localdate()

    def get_overdue_days(self, obj):
        from django.utils import timezone

        if not self.get_is_overdue(obj):
            return 0
        return (timezone.localdate() - obj.expected_return_date).days

    def _resolve_branch(self, val):
        if not val:
            return None
        if str(val).isdigit():
            return Branch.objects.filter(pk=int(val)).first()
        return (
            Branch.objects.filter(code__iexact=str(val).strip()).first()
            or Branch.objects.filter(name__iexact=str(val).strip()).first()
        )

    def validate(self, attrs):
        t_type = attrs.get("transfer_type") or "Internal"
        item_val = attrs.get("item")
        if not item_val:
            raise serializers.ValidationError({"item": "Item code or ID is required."})
        if str(item_val).isdigit():
            item_obj = Item.objects.filter(pk=int(item_val)).first()
        else:
            item_obj = Item.objects.filter(code__iexact=str(item_val).strip()).first()
        if not item_obj:
            raise serializers.ValidationError({"item": f"Item '{item_val}' not found."})

        from_val = attrs.get("from_branch")
        to_val = attrs.get("to_branch")
        from_branch_obj = self._resolve_branch(from_val) if from_val else None
        to_branch_obj = self._resolve_branch(to_val) if to_val else None

        if from_val and not from_branch_obj:
            raise serializers.ValidationError({"from_branch": f"Warehouse '{from_val}' not found."})
        if to_val and not to_branch_obj:
            raise serializers.ValidationError({"to_branch": f"Warehouse '{to_val}' not found."})

        if t_type == "Internal":
            if not from_branch_obj:
                raise serializers.ValidationError({"from_branch": "Source warehouse is required."})
            if not to_branch_obj:
                raise serializers.ValidationError({"to_branch": "Destination warehouse is required."})
            if from_branch_obj.id == to_branch_obj.id:
                raise serializers.ValidationError({"to_branch": "Source and destination warehouses cannot be the same."})
        elif t_type == "Loan Out":
            if not from_branch_obj:
                raise serializers.ValidationError({"from_branch": "Source warehouse is required when lending stock."})
            if not (attrs.get("party_name") or "").strip():
                raise serializers.ValidationError({"party_name": "External company / party name is required."})
            to_branch_obj = None
        elif t_type == "Loan In":
            if not to_branch_obj:
                raise serializers.ValidationError({"to_branch": "Receiving warehouse is required when borrowing stock."})
            if not (attrs.get("party_name") or "").strip():
                raise serializers.ValidationError({"party_name": "External company / party name is required."})
            from_branch_obj = None
        elif t_type == "Loan Return":
            if not from_branch_obj and not to_branch_obj:
                raise serializers.ValidationError({"detail": "Select either receiving warehouse (return from borrower) or source warehouse (return to lender)."})
            if not (attrs.get("party_name") or "").strip():
                raise serializers.ValidationError({"party_name": "External company / party name is required."})

        qty = attrs.get("quantity")
        if not qty or qty <= Decimal("0"):
            raise serializers.ValidationError({"quantity": "Quantity must be greater than zero."})

        attrs["transfer_type"] = t_type
        attrs["resolved_item"] = item_obj
        attrs["resolved_from"] = from_branch_obj
        attrs["resolved_to"] = to_branch_obj
        return attrs

    def create(self, validated_data):
        from django.db import transaction
        from django.core.exceptions import ValidationError as DjangoValidationError
        import time

        t_type = validated_data.get("transfer_type", "Internal")
        item = validated_data["resolved_item"]
        from_b = validated_data["resolved_from"]
        to_b = validated_data["resolved_to"]
        qty = validated_data["quantity"]
        party_name = (validated_data.get("party_name") or "").strip()
        notes = validated_data.get("notes", "")
        unit_val = validated_data.get("unit_value") or item.selling_price or item.purchase_price or Decimal("0.00")
        user = self.context.get("request").user if self.context.get("request") else None

        prefix = "TRF" if t_type == "Internal" else "LN"
        code = f"{prefix}-{int(time.time() * 1000) % 10000000}"
        while StockTransfer.objects.filter(code=code).exists():
            code = f"{prefix}-{int(time.time() * 1000) % 10000000}"

        try:
            with transaction.atomic():
                if t_type == "Internal":
                    record_stock_movement(
                        item=item,
                        branch=from_b,
                        movement_type="Transfer Out",
                        direction="OUT",
                        quantity=qty,
                        unit_cost=unit_val,
                        reference_document=code,
                        notes=f"Transfer to {to_b.name}. {notes}".strip(),
                        user=user,
                        check_duplicate=False,
                        allow_negative=False,
                    )
                    record_stock_movement(
                        item=item,
                        branch=to_b,
                        movement_type="Transfer In",
                        direction="IN",
                        quantity=qty,
                        unit_cost=unit_val,
                        reference_document=code,
                        notes=f"Transfer from {from_b.name}. {notes}".strip(),
                        user=user,
                        check_duplicate=False,
                        allow_negative=False,
                    )
                elif t_type == "Loan Out":
                    record_stock_movement(
                        item=item,
                        branch=from_b,
                        movement_type="Loan Out",
                        direction="OUT",
                        quantity=qty,
                        unit_cost=unit_val,
                        reference_document=code,
                        notes=f"Loaned to {party_name}. {notes}".strip(),
                        user=user,
                        check_duplicate=False,
                        allow_negative=False,
                    )
                elif t_type == "Loan In":
                    record_stock_movement(
                        item=item,
                        branch=to_b,
                        movement_type="Loan In",
                        direction="IN",
                        quantity=qty,
                        unit_cost=unit_val,
                        reference_document=code,
                        notes=f"Borrowed from {party_name}. {notes}".strip(),
                        user=user,
                        check_duplicate=False,
                        allow_negative=False,
                    )
                elif t_type == "Loan Return":
                    if to_b:
                        record_stock_movement(
                            item=item,
                            branch=to_b,
                            movement_type="Loan Return",
                            direction="IN",
                            quantity=qty,
                            unit_cost=unit_val,
                            reference_document=code,
                            notes=f"Loan returned by {party_name}. {notes}".strip(),
                            user=user,
                            check_duplicate=False,
                            allow_negative=False,
                        )
                    elif from_b:
                        record_stock_movement(
                            item=item,
                            branch=from_b,
                            movement_type="Loan Return",
                            direction="OUT",
                            quantity=qty,
                            unit_cost=unit_val,
                            reference_document=code,
                            notes=f"Borrowed stock returned to {party_name}. {notes}".strip(),
                            user=user,
                            check_duplicate=False,
                            allow_negative=False,
                        )

                transfer = StockTransfer.objects.create(
                    code=code,
                    transfer_type=t_type,
                    item=item,
                    from_branch=from_b,
                    to_branch=to_b,
                    party_name=party_name,
                    party_phone=(validated_data.get("party_phone") or "").strip(),
                    contact_person=(validated_data.get("contact_person") or "").strip(),
                    loan_reason=(validated_data.get("loan_reason") or "").strip(),
                    party_gstin=(validated_data.get("party_gstin") or "").strip().upper(),
                    party_address=(validated_data.get("party_address") or "").strip(),
                    expected_return_date=validated_data.get("expected_return_date"),
                    transfer_date=validated_data.get("transfer_date") or timezone.localdate(),
                    unit_value=unit_val,
                    quantity=qty,
                    status="Completed",
                    notes=notes,
                    created_by=user,
                )
                return transfer
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"detail": str(exc.message if hasattr(exc, "message") else exc)})


class CustomerReserveMovementSerializer(serializers.ModelSerializer):
    """Serializes immutable movements for customer-reserved store boxes."""

    class Meta:
        model = CustomerReserveMovement
        fields = [
            "id",
            "movement_type",
            "quantity",
            "balance_after",
            "handover_to",
            "reference",
            "notes",
            "created_by",
            "created_by_name",
            "created_at",
        ]
        read_only_fields = fields


class CustomerReserveStockSerializer(serializers.ModelSerializer):
    """Serializes customer extra/buffer stock boxes with location & live remaining balance."""

    customer_name = serializers.CharField(source="customer.name", read_only=True)
    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    uom_code = serializers.CharField(source="item.uom.code", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    sales_order_code = serializers.CharField(source="sales_order.code", read_only=True)
    production_order_code = serializers.CharField(source="production_order.code", read_only=True)
    movements = CustomerReserveMovementSerializer(many=True, read_only=True)

    class Meta:
        model = CustomerReserveStock
        fields = [
            "id",
            "uuid",
            "code",
            "customer",
            "customer_name",
            "item",
            "item_code",
            "item_name",
            "uom_code",
            "branch",
            "branch_name",
            "sales_order",
            "sales_order_code",
            "production_order",
            "production_order_code",
            "storage_location",
            "initial_quantity",
            "issued_quantity",
            "remaining_quantity",
            "status",
            "notes",
            "movements",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "issued_quantity",
            "remaining_quantity",
            "status",
            "movements",
            "created_at",
            "updated_at",
        ]

    def create(self, validated_data):
        from django.db import transaction
        from apps.finance.models import FinanceSequence

        request = self.context.get("request")
        user = request.user if request and getattr(request, "user", None) and request.user.is_authenticated else None

        if not validated_data.get("code"):
            validated_data["code"] = FinanceSequence.next_code("RES")

        qty = validated_data["initial_quantity"]
        validated_data["issued_quantity"] = Decimal("0.0000")
        validated_data["remaining_quantity"] = qty
        validated_data["status"] = "Stored"

        with transaction.atomic():
            reserve = CustomerReserveStock.objects.create(**validated_data)
            CustomerReserveMovement.objects.create(
                reserve=reserve,
                movement_type="Store In",
                quantity=qty,
                balance_after=qty,
                reference=reserve.sales_order.code if reserve.sales_order else (reserve.production_order.code if reserve.production_order else ""),
                notes=f"Stored at {reserve.storage_location}. {reserve.notes}".strip(),
                created_by=user,
                created_by_name=getattr(user, "name", "") or "System",
            )
            return reserve

