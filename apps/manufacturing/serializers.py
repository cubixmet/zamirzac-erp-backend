"""
Serializers for Manufacturing application.
Covers Production Orders, BOM requirement snapshots, batch code auto-generation,
status transitions, and transactional completion.
"""

from decimal import Decimal

from django.db import transaction
from rest_framework import serializers

from apps.catalog.models import BillOfMaterials, Item
from apps.manufacturing.models import (
    ManufacturingSequence,
    ProductionOrder,
    ProductionOrderLine,
)


class ProductionOrderLineSerializer(serializers.ModelSerializer):
    """
    Serializes component lines snapshotted from BOM or provided manually.
    """

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    item_unit = serializers.CharField(source="item.uom.code", read_only=True)

    class Meta:
        model = ProductionOrderLine
        fields = [
            "id",
            "item",
            "item_code",
            "item_name",
            "item_unit",
            "planned_quantity",
            "actual_quantity",
            "wastage_percentage",
            "notes",
        ]
        read_only_fields = [
            "id",
            "item_code",
            "item_name",
            "item_unit",
        ]


class ProductionOrderSerializer(serializers.ModelSerializer):
    """
    Serializes Production Orders.
    Handles automatic sequential numbering (PRD-0001), batch generation (B260929-01),
    BOM requirement snapshots, and status transition rules.
    """

    product_code = serializers.CharField(source="product.code", read_only=True)
    product_name = serializers.CharField(source="product.name", read_only=True)
    product_unit = serializers.CharField(source="product.uom.code", read_only=True)
    bom_code = serializers.CharField(source="bom.code", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    sales_order_code = serializers.CharField(source="sales_order.code", read_only=True)
    assigned_to_name = serializers.CharField(source="assigned_to.name", read_only=True)
    handover_notes_count = serializers.SerializerMethodField()
    latest_handover_note = serializers.SerializerMethodField()

    code = serializers.CharField(required=False, allow_blank=True)
    batch_number = serializers.CharField(required=False, allow_blank=True)
    lines = ProductionOrderLineSerializer(many=True, required=False)

    class Meta:
        model = ProductionOrder
        fields = [
            "id",
            "uuid",
            "code",
            "product",
            "product_code",
            "product_name",
            "product_unit",
            "bom",
            "bom_code",
            "branch",
            "branch_name",
            "planned_quantity",
            "produced_quantity",
            "wastage_quantity",
            "order_date",
            "batch_number",
            "customer",
            "customer_name",
            "sales_order",
            "sales_order_code",
            "purpose_notes",
            "assigned_to",
            "assigned_to_name",
            "status",
            "notes",
            "handover_doc",
            "handover_notes_count",
            "latest_handover_note",
            "lines",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "produced_quantity",
            "wastage_quantity",
            "created_at",
            "updated_at",
        ]

    def validate_handover_doc(self, value):
        from apps.common.utils import sanitize_rich_html
        return sanitize_rich_html(value)

    def get_handover_notes_count(self, obj) -> int:
        return obj.handover_entries.count()

    def get_latest_handover_note(self, obj):
        latest = obj.handover_entries.first()
        if not latest:
            return None
        return {
            "stage": latest.stage,
            "author_name": latest.author_name,
            "note_html": latest.note_html,
            "created_at": latest.created_at.isoformat() if latest.created_at else None,
        }

    def validate_code(self, value):
        if value:
            code = value.strip().upper()
            qs = ProductionOrder.objects.filter(code=code)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    f"Production order with code '{code}' already exists."
                )
            return code
        return value

    def validate_batch_number(self, value):
        if value:
            batch = value.strip()
            qs = ProductionOrder.objects.filter(batch_number=batch)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    f"Production batch with number '{batch}' already exists."
                )
            return batch
        return value

    def validate_product(self, value):
        if value.item_type != "Finished Good":
            raise serializers.ValidationError(
                f"Item '{value.name}' ({value.code}) has type '{value.item_type}'. Only 'Finished Good' items can be manufactured."
            )
        return value

    def validate(self, attrs):
        product = attrs.get("product", getattr(self.instance, "product", None))
        bom = attrs.get("bom", getattr(self.instance, "bom", None))
        lines_data = attrs.get("lines", None)

        if not self.instance:
            # Creation validation
            initial_status = attrs.get("status", "Draft")
            if initial_status not in ["Draft", "Planned"]:
                raise serializers.ValidationError(
                    {
                        "status": f"New production orders must be created in 'Draft' or 'Planned' state, not '{initial_status}'."
                    }
                )

            # Check BOM availability if lines are not provided
            if lines_data is None:
                if not bom:
                    bom = BillOfMaterials.objects.filter(
                        finished_good=product, status="Active"
                    ).first()
                    if not bom:
                        raise serializers.ValidationError(
                            {
                                "bom": f"No active Bill of Materials found for product '{product.code}'. Please define a BOM or pass component lines."
                            }
                        )
                    attrs["bom"] = bom
        else:
            # Status transition validation on update
            current_status = self.instance.status
            new_status = attrs.get("status", current_status)

            if current_status == "Completed":
                raise serializers.ValidationError(
                    {"status": "Cannot modify an already Completed production order."}
                )
            if current_status == "Cancelled":
                raise serializers.ValidationError(
                    {"status": "Cannot modify a Cancelled production order."}
                )

            allowed_transitions = {
                "Draft": ["Draft", "Planned", "Cancelled"],
                "Planned": ["Draft", "Planned", "In Production", "Cancelled"],
                "In Production": ["In Production", "Completed", "Cancelled"],
            }
            if new_status not in allowed_transitions.get(current_status, []):
                raise serializers.ValidationError(
                    {
                        "status": f"Invalid status transition from '{current_status}' to '{new_status}'."
                    }
                )

        return attrs

    def create(self, validated_data):
        lines_data = validated_data.pop("lines", None)
        code = validated_data.get("code")
        if not code:
            code = ManufacturingSequence.next_code("PRD")
            validated_data["code"] = code

        batch_number = validated_data.get("batch_number")
        if not batch_number:
            order_date = validated_data["order_date"]
            date_str = order_date.strftime("%y%m%d")
            batch_number = ManufacturingSequence.next_batch(date_str)
            validated_data["batch_number"] = batch_number

        if not validated_data.get("branch"):
            from apps.core.models import Branch
            request = self.context.get("request")
            user_branch = getattr(request.user, "branch", None) if request and hasattr(request, "user") else None
            validated_data["branch"] = user_branch or Branch.objects.first()

        if not validated_data.get("assigned_to"):
            request = self.context.get("request")
            if request and hasattr(request, "user") and request.user.is_authenticated:
                validated_data["assigned_to"] = request.user

        sales_order = validated_data.get("sales_order")
        if sales_order:
            if not validated_data.get("customer"):
                validated_data["customer"] = sales_order.customer
            if not validated_data.get("handover_doc") and sales_order.handover_doc:
                validated_data["handover_doc"] = sales_order.handover_doc

        with transaction.atomic():
            order = ProductionOrder.objects.create(**validated_data)

            if lines_data is not None:
                # Custom/explicitly provided lines
                for line_data in lines_data:
                    ProductionOrderLine.objects.create(
                        production_order=order, **line_data
                    )
            else:
                # Snapshot from referenced BOM (only if a BOM is specified)
                bom = order.bom
                if bom is not None:
                    planned_qty = order.planned_quantity
                    for bom_line in bom.lines.all():
                        net_qty = (planned_qty * bom_line.quantity) / bom.output_quantity
                        req_qty = round(
                            net_qty
                            * (
                                Decimal("1.00")
                                + bom_line.wastage_percentage / Decimal("100.00")
                            ),
                            4,
                        )
                        ProductionOrderLine.objects.create(
                            production_order=order,
                            item=bom_line.component_item,
                            planned_quantity=req_qty,
                            actual_quantity=Decimal("0.0000"),
                            wastage_percentage=bom_line.wastage_percentage,
                            notes=bom_line.notes,
                        )

            return order

    def update(self, instance, validated_data):
        lines_data = validated_data.pop("lines", None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        with transaction.atomic():
            instance.save()
            if lines_data is not None:
                instance.lines.all().delete()
                for line_data in lines_data:
                    ProductionOrderLine.objects.create(
                        production_order=instance, **line_data
                    )
            return instance


class ComponentConsumptionInputSerializer(serializers.Serializer):
    """Line input for recording actual component usage on order completion."""

    item = serializers.PrimaryKeyRelatedField(queryset=Item.objects.all())
    actual_quantity = serializers.DecimalField(
        max_digits=12,
        decimal_places=4,
        min_value=Decimal("0.0000"),
    )


class CompleteProductionOrderSerializer(serializers.Serializer):
    """
    Serializer for the transactional 'complete' action.
    Validates output quantities and component actual consumptions.
    """

    produced_quantity = serializers.DecimalField(
        max_digits=12,
        decimal_places=4,
        min_value=Decimal("0.0001"),
    )
    wastage_quantity = serializers.DecimalField(
        max_digits=12,
        decimal_places=4,
        min_value=Decimal("0.0000"),
        required=False,
    )
    consumptions = ComponentConsumptionInputSerializer(many=True, required=False)
    reserve_excess_quantity = serializers.DecimalField(
        max_digits=12,
        decimal_places=4,
        min_value=Decimal("0.0000"),
        required=False,
        default=Decimal("0.0000"),
    )
    reserve_storage_location = serializers.CharField(
        max_length=120,
        required=False,
        allow_blank=True,
        default="",
    )
    reserve_notes = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        order = self.context["order"]
        if order.status != "In Production":
            raise serializers.ValidationError(
                f"Only orders in 'In Production' state can be completed. Current state: '{order.status}'."
            )

        produced = attrs["produced_quantity"]
        if produced <= Decimal("0.0000"):
            raise serializers.ValidationError(
                {
                    "produced_quantity": "Produced quantity must be strictly greater than zero."
                }
            )

        # Default wastage if not explicitly supplied
        if "wastage_quantity" not in attrs:
            wastage = max(Decimal("0.0000"), order.planned_quantity - produced)
            attrs["wastage_quantity"] = wastage

        return attrs
