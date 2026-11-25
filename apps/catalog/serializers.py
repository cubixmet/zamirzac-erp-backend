"""
Serializers for Category, Unit of Measure, Item, and Bill of Materials (BOM).
Conforms strictly to frontend contracts in src/data/ops.ts.
"""

from decimal import Decimal
from rest_framework import serializers
from apps.catalog.models import (
    BillOfMaterials,
    BOMLine,
    Category,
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
            "min_stock_alert",
            "max_stock_level",
            "primary_supplier",
            "supplier_name",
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


class StockTransferSerializer(serializers.ModelSerializer):
    """
    Serializes inter-warehouse Stock Transfers and coordinates atomic ledger entries.
    """

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    from_branch_code = serializers.CharField(source="from_branch.code", read_only=True)
    from_branch_name = serializers.CharField(source="from_branch.name", read_only=True)
    to_branch_code = serializers.CharField(source="to_branch.code", read_only=True)
    to_branch_name = serializers.CharField(source="to_branch.name", read_only=True)
    uom_code = serializers.CharField(source="item.uom.code", read_only=True)
    created_by_name = serializers.CharField(source="created_by.name", read_only=True)

    # Input helpers
    item = serializers.CharField(write_only=True, required=False)
    from_branch = serializers.CharField(write_only=True, required=False)
    to_branch = serializers.CharField(write_only=True, required=False)

    class Meta:
        model = StockTransfer
        fields = [
            "id",
            "code",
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
            "transfer_date",
            "status",
            "created_at",
            "updated_at",
        ]

    def validate(self, attrs):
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
        if not from_val:
            raise serializers.ValidationError({"from_branch": "Source warehouse is required."})
        if str(from_val).isdigit():
            from_branch_obj = Branch.objects.filter(pk=int(from_val)).first()
        else:
            from_branch_obj = Branch.objects.filter(code__iexact=str(from_val).strip()).first()
            if not from_branch_obj:
                from_branch_obj = Branch.objects.filter(name__iexact=str(from_val).strip()).first()
        if not from_branch_obj:
            raise serializers.ValidationError({"from_branch": f"Warehouse '{from_val}' not found."})

        to_val = attrs.get("to_branch")
        if not to_val:
            raise serializers.ValidationError({"to_branch": "Destination warehouse is required."})
        if str(to_val).isdigit():
            to_branch_obj = Branch.objects.filter(pk=int(to_val)).first()
        else:
            to_branch_obj = Branch.objects.filter(code__iexact=str(to_val).strip()).first()
            if not to_branch_obj:
                to_branch_obj = Branch.objects.filter(name__iexact=str(to_val).strip()).first()
        if not to_branch_obj:
            raise serializers.ValidationError({"to_branch": f"Warehouse '{to_val}' not found."})

        if from_branch_obj.id == to_branch_obj.id:
            raise serializers.ValidationError({"to_branch": "Source and destination warehouses cannot be the same."})

        qty = attrs.get("quantity")
        if not qty or qty <= Decimal("0"):
            raise serializers.ValidationError({"quantity": "Quantity must be greater than zero."})

        attrs["resolved_item"] = item_obj
        attrs["resolved_from"] = from_branch_obj
        attrs["resolved_to"] = to_branch_obj
        return attrs

    def create(self, validated_data):
        from django.db import transaction
        from django.core.exceptions import ValidationError as DjangoValidationError
        import time

        item = validated_data["resolved_item"]
        from_b = validated_data["resolved_from"]
        to_b = validated_data["resolved_to"]
        qty = validated_data["quantity"]
        notes = validated_data.get("notes", "")
        user = self.context.get("request").user if self.context.get("request") else None

        code = f"TRF-{int(time.time())}"

        try:
            with transaction.atomic():
                # 1. Record Transfer Out from source branch
                record_stock_movement(
                    item=item,
                    branch=from_b,
                    movement_type="Transfer Out",
                    direction="OUT",
                    quantity=qty,
                    reference_document=code,
                    notes=f"Transfer to {to_b.name}. {notes}".strip(),
                    user=user,
                    check_duplicate=False,
                    allow_negative=False,
                )
                # 2. Record Transfer In to destination branch
                record_stock_movement(
                    item=item,
                    branch=to_b,
                    movement_type="Transfer In",
                    direction="IN",
                    quantity=qty,
                    reference_document=code,
                    notes=f"Transfer from {from_b.name}. {notes}".strip(),
                    user=user,
                    check_duplicate=False,
                    allow_negative=False,
                )
                # 3. Create StockTransfer record
                transfer = StockTransfer.objects.create(
                    code=code,
                    item=item,
                    from_branch=from_b,
                    to_branch=to_b,
                    quantity=qty,
                    status="Completed",
                    notes=notes,
                    created_by=user,
                )
                return transfer
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"detail": str(exc.message if hasattr(exc, "message") else exc)})

