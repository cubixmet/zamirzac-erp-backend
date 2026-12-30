"""
Serializers for Purchase Orders, Purchase Bills, and Purchase Returns.
Enforces strict server-side Decimal computations, GST splits, and return quantity limits.
"""

from decimal import Decimal
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Sum
from rest_framework import serializers

from apps.core.models import Company
from apps.purchases.models import (
    PurchaseBill,
    PurchaseBillLine,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReturn,
    PurchaseReturnLine,
    PurchaseSequence,
)

SAFE_POSTED_BILL_FIELDS = {"notes"}


def _validate_purchase_line_amounts(attrs: dict) -> dict:
    """Validate quantity, price, discount, and tax bounds on purchase line payloads."""
    qty = attrs.get("quantity")
    if qty is not None and qty <= Decimal("0.0000"):
        raise serializers.ValidationError({"quantity": "Quantity must be greater than zero."})
    unit_price = attrs.get("unit_price")
    if unit_price is not None and unit_price < Decimal("0.00"):
        raise serializers.ValidationError({"unit_price": "Unit price cannot be negative."})
    discount_pct = attrs.get("discount_percentage")
    if discount_pct is not None and (discount_pct < Decimal("0.00") or discount_pct > Decimal("100.00")):
        raise serializers.ValidationError({"discount_percentage": "Discount percentage must be between 0 and 100."})
    tax_rate = attrs.get("tax_rate")
    if tax_rate is not None and (tax_rate < Decimal("0.00") or tax_rate > Decimal("100.00")):
        raise serializers.ValidationError({"tax_rate": "Tax rate must be between 0 and 100."})
    return attrs


class PurchaseOrderLineSerializer(serializers.ModelSerializer):
    """
    Serializes Purchase Order lines with server-computed financial fields.
    """

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    hsn_code = serializers.CharField(source="item.hsn_code", read_only=True, default="")

    def validate(self, attrs):
        return _validate_purchase_line_amounts(attrs)

    class Meta:
        model = PurchaseOrderLine
        fields = [
            "id",
            "item",
            "item_code",
            "item_name",
            "hsn_code",
            "quantity",
            "unit_price",
            "discount_percentage",
            "tax_rate",
            "gross_amount",
            "discount_amount",
            "taxable_amount",
            "tax_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "line_total",
            "notes",
        ]
        read_only_fields = [
            "id",
            "gross_amount",
            "discount_amount",
            "taxable_amount",
            "tax_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "line_total",
        ]


class PurchaseOrderSerializer(serializers.ModelSerializer):
    """
    Serializes Purchase Orders with nested writable lines and atomic total aggregation.
    """

    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    code = serializers.CharField(required=False, allow_blank=True)
    lines = PurchaseOrderLineSerializer(many=True, required=False)

    class Meta:
        model = PurchaseOrder
        fields = [
            "id",
            "uuid",
            "code",
            "order_mode",
            "supplier",
            "supplier_name",
            "branch",
            "order_date",
            "expected_delivery_date",
            "status",
            "notes",
            "gross_amount",
            "discount_amount",
            "taxable_amount",
            "tax_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "total_amount",
            "created_by",
            "lines",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "gross_amount",
            "discount_amount",
            "taxable_amount",
            "tax_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "total_amount",
            "created_by",
            "created_at",
            "updated_at",
        ]

    def validate_code(self, value):
        if value:
            code = value.strip().upper()
            qs = PurchaseOrder.objects.filter(code=code)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    f"Purchase order with code '{code}' already exists."
                )
            return code
        return value

    def _resolve_states(self, branch, supplier):
        branch_state = None
        if branch and branch.state_code:
            branch_state = branch.state_code
        else:
            comp = Company.objects.first()
            if comp and comp.state_code:
                branch_state = comp.state_code

        supplier_state = supplier.state_code if supplier else None
        return branch_state, supplier_state

    def create(self, validated_data):
        lines_data = validated_data.pop("lines", [])
        code = validated_data.get("code")
        if not code:
            code = PurchaseSequence.next_code("PO")
            validated_data["code"] = code

        branch = validated_data.get("branch")
        supplier = validated_data.get("supplier")
        branch_state, supplier_state = self._resolve_states(branch, supplier)

        with transaction.atomic():
            order = PurchaseOrder.objects.create(**validated_data)
            for line_data in lines_data:
                line = PurchaseOrderLine(order=order, **line_data)
                line.compute_amounts(branch_state, supplier_state)
                line.save()

            order.recalculate_totals()
            order.save()
            return order

    def update(self, instance, validated_data):
        lines_data = validated_data.pop("lines", None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        branch_state, supplier_state = self._resolve_states(
            instance.branch, instance.supplier
        )

        with transaction.atomic():
            instance.save()
            if lines_data is not None:
                instance.lines.all().delete()
                for line_data in lines_data:
                    line = PurchaseOrderLine(order=instance, **line_data)
                    line.compute_amounts(branch_state, supplier_state)
                    line.save()

            instance.recalculate_totals()
            instance.save()
            return instance


class PurchaseBillLineSerializer(serializers.ModelSerializer):
    """
    Serializes Purchase Bill item lines.
    """

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    hsn_code = serializers.CharField(source="item.hsn_code", read_only=True, default="")

    def validate(self, attrs):
        return _validate_purchase_line_amounts(attrs)

    class Meta:
        model = PurchaseBillLine
        fields = [
            "id",
            "item",
            "item_code",
            "item_name",
            "hsn_code",
            "quantity",
            "unit_price",
            "discount_percentage",
            "tax_rate",
            "gross_amount",
            "discount_amount",
            "taxable_amount",
            "tax_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "line_total",
        ]
        read_only_fields = [
            "id",
            "gross_amount",
            "discount_amount",
            "taxable_amount",
            "tax_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "line_total",
        ]


class PurchaseBillSerializer(serializers.ModelSerializer):
    """
    Serializes Purchase Bills with independent stage and payment status tracking.
    """

    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    supplier_gstin = serializers.CharField(source="supplier.gstin", read_only=True)
    purchase_order_code = serializers.CharField(
        source="purchase_order.code", read_only=True
    )
    code = serializers.CharField(required=False, allow_blank=True)
    lines = PurchaseBillLineSerializer(many=True, required=False)

    class Meta:
        model = PurchaseBill
        fields = [
            "id",
            "uuid",
            "code",
            "supplier_bill_no",
            "supplier",
            "supplier_name",
            "supplier_gstin",
            "purchase_order",
            "purchase_order_code",
            "branch",
            "bill_date",
            "due_date",
            "stage",
            "payment_status",
            "source",
            "gross_amount",
            "discount_amount",
            "taxable_amount",
            "tax_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "total_amount",
            "paid_amount",
            "balance_amount",
            "notes",
            "lines",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "gross_amount",
            "discount_amount",
            "taxable_amount",
            "tax_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "total_amount",
            "balance_amount",
            "created_at",
            "updated_at",
        ]

    def validate_code(self, value):
        if value:
            code = value.strip().upper()
            qs = PurchaseBill.objects.filter(code=code)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    f"Purchase bill with code '{code}' already exists."
                )
            return code
        return value

    def validate(self, attrs):
        paid = attrs.get(
            "paid_amount", getattr(self.instance, "paid_amount", Decimal("0.00"))
        )
        if paid < Decimal("0.00"):
            raise serializers.ValidationError(
                {"paid_amount": "Paid amount cannot be negative."}
            )
        return attrs

    def _resolve_states(self, branch, supplier):
        branch_state = None
        if branch and branch.state_code:
            branch_state = branch.state_code
        else:
            comp = Company.objects.first()
            if comp and comp.state_code:
                branch_state = comp.state_code

        supplier_state = supplier.state_code if supplier else None
        return branch_state, supplier_state

    def _run_post_purchase_bill(self, bill: PurchaseBill):
        from apps.purchases.services.posting import post_purchase_bill

        user = getattr(self.context.get("request"), "user", None)
        try:
            posted_bill, _ = post_purchase_bill(bill, user=user)
            return posted_bill
        except DjangoValidationError as exc:
            detail = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
            raise serializers.ValidationError({"detail": detail}) from exc

    def create(self, validated_data):
        lines_data = validated_data.pop("lines", [])
        requested_stage = validated_data.get("stage", "Draft")
        if requested_stage == "Posted":
            # Persist pre-post stage first so post_purchase_bill executes atomically before marking Posted.
            validated_data["stage"] = "Draft"

        code = validated_data.get("code")
        if not code:
            code = PurchaseSequence.next_code(
                "BILL",
                doc_date=validated_data.get("bill_date"),
                monthly=True,
            )
            validated_data["code"] = code

        branch = validated_data.get("branch")
        supplier = validated_data.get("supplier")
        branch_state, supplier_state = self._resolve_states(branch, supplier)

        with transaction.atomic():
            bill = PurchaseBill.objects.create(**validated_data)
            for line_data in lines_data:
                line = PurchaseBillLine(bill=bill, **line_data)
                line.compute_amounts(branch_state, supplier_state)
                line.save()

            bill.recalculate_totals()
            if bill.paid_amount > bill.total_amount:
                raise serializers.ValidationError(
                    {
                        "paid_amount": f"Paid amount ({bill.paid_amount}) cannot exceed total bill amount ({bill.total_amount})."
                    }
                )
            bill.save()
            if requested_stage == "Posted":
                bill = self._run_post_purchase_bill(bill)
            return bill

    def update(self, instance, validated_data):
        lines_data = validated_data.pop("lines", None)

        with transaction.atomic():
            locked_instance = PurchaseBill.objects.select_for_update().get(pk=instance.pk)
            prev_stage = locked_instance.stage
            requested_stage = validated_data.get("stage", prev_stage)

            if prev_stage == "Cancelled":
                raise serializers.ValidationError(
                    {
                        "detail": (
                            "Cancelled/voided purchase bills are immutable and cannot be modified."
                        )
                    }
                )

            if prev_stage == "Posted":
                if lines_data is not None:
                    raise serializers.ValidationError(
                        {
                            "lines": (
                                "Cannot modify line items on an already posted purchase bill. "
                                "Create a Purchase Return or Debit Note instead."
                            )
                        }
                    )
                disallowed = [
                    key
                    for key in validated_data
                    if key not in SAFE_POSTED_BILL_FIELDS
                ]
                if disallowed:
                    raise serializers.ValidationError(
                        {
                            "detail": (
                                "Posted purchase bills are immutable accounting records "
                                f"(cannot modify: {', '.join(sorted(disallowed))}). "
                                "Create a Purchase Return or Debit Note instead; only notes may be edited."
                            )
                        }
                    )

            for attr, value in validated_data.items():
                if attr == "stage" and requested_stage == "Posted" and prev_stage != "Posted":
                    continue
                setattr(locked_instance, attr, value)

            branch_state, supplier_state = self._resolve_states(
                locked_instance.branch, locked_instance.supplier
            )

            locked_instance.save()
            if lines_data is not None:
                locked_instance.lines.all().delete()
                for line_data in lines_data:
                    line = PurchaseBillLine(bill=locked_instance, **line_data)
                    line.compute_amounts(branch_state, supplier_state)
                    line.save()

            locked_instance.recalculate_totals()
            if locked_instance.paid_amount > locked_instance.total_amount:
                raise serializers.ValidationError(
                    {
                        "paid_amount": f"Paid amount ({locked_instance.paid_amount}) cannot exceed total bill amount ({locked_instance.total_amount})."
                    }
                )
            locked_instance.save()

            if prev_stage != "Posted" and requested_stage == "Posted":
                locked_instance = self._run_post_purchase_bill(locked_instance)

            return locked_instance


class PurchaseReturnLineSerializer(serializers.ModelSerializer):
    """
    Serializes Purchase Return lines with server-computed tax and totals.
    """

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)

    class Meta:
        model = PurchaseReturnLine
        fields = [
            "id",
            "item",
            "item_code",
            "item_name",
            "quantity",
            "unit_price",
            "tax_rate",
            "tax_amount",
            "line_total",
            "reason",
        ]
        read_only_fields = [
            "id",
            "tax_amount",
            "line_total",
        ]


class PurchaseReturnSerializer(serializers.ModelSerializer):
    """
    Serializes Purchase Returns and strictly validates returnable quantities against the original bill.
    """

    bill_code = serializers.CharField(source="bill.code", read_only=True)
    supplier_name = serializers.CharField(source="bill.supplier.name", read_only=True)
    code = serializers.CharField(required=False, allow_blank=True)
    lines = PurchaseReturnLineSerializer(many=True, required=False)

    class Meta:
        model = PurchaseReturn
        fields = [
            "id",
            "uuid",
            "code",
            "bill",
            "bill_code",
            "supplier_name",
            "return_date",
            "reason",
            "status",
            "total_amount",
            "notes",
            "lines",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "total_amount",
            "created_at",
            "updated_at",
        ]

    def validate_code(self, value):
        if value:
            code = value.strip().upper()
            qs = PurchaseReturn.objects.filter(code=code)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    f"Purchase return with code '{code}' already exists."
                )
            return code
        return value

    def validate(self, attrs):
        bill = attrs.get("bill", getattr(self.instance, "bill", None))
        if not bill:
            raise serializers.ValidationError(
                {"bill": "Original purchase bill is required."}
            )

        # Bill must be at least confirmed or posted
        if bill.stage not in ["Confirmed", "Posted"]:
            raise serializers.ValidationError(
                {
                    "bill": f"Cannot create returns against a bill in '{bill.stage}' stage. Bill must be Confirmed or Posted."
                }
            )

        return attrs

    def _validate_return_lines(self, bill, lines_data, instance=None):
        """
        Validates that:
        1. Each item exists on the original bill.
        2. Quantity is > 0.
        3. Total returned quantity does not exceed original bill line quantity
           minus previously approved/pending/active returns.
        """
        active_statuses = ["Pending", "Approved", "Debit note issued"]

        for line_data in lines_data:
            item = line_data["item"]
            qty = line_data["quantity"]

            if qty <= Decimal("0.0000"):
                raise serializers.ValidationError(
                    {
                        "lines": f"Return quantity for item {item.code} must be strictly greater than zero."
                    }
                )

            # Check if item was on original bill
            bill_lines = bill.lines.filter(item=item)
            if not bill_lines.exists():
                raise serializers.ValidationError(
                    {
                        "lines": f"Item {item.code} ({item.name}) was not billed on {bill.code}."
                    }
                )

            billed_qty = bill_lines.aggregate(t=Sum("quantity"))["t"] or Decimal("0.00")

            # Calculate already consumed return quantity
            existing_returns_qs = PurchaseReturnLine.objects.filter(
                return_order__bill=bill,
                item=item,
                return_order__status__in=active_statuses,
            )
            if instance:
                existing_returns_qs = existing_returns_qs.exclude(return_order=instance)

            previously_returned = existing_returns_qs.aggregate(t=Sum("quantity"))[
                "t"
            ] or Decimal("0.00")
            remaining = billed_qty - previously_returned

            if qty > remaining:
                raise serializers.ValidationError(
                    {
                        "lines": f"Requested return quantity {qty} exceeds remaining returnable quantity {remaining} for item {item.code}."
                    }
                )

    def create(self, validated_data):
        lines_data = validated_data.pop("lines", [])
        code = validated_data.get("code")
        if not code:
            code = PurchaseSequence.next_code("PR")
            validated_data["code"] = code

        bill = validated_data["bill"]

        with transaction.atomic():
            self._validate_return_lines(bill, lines_data)
            return_order = PurchaseReturn.objects.create(**validated_data)

            for line_data in lines_data:
                line = PurchaseReturnLine(return_order=return_order, **line_data)
                line.compute_amounts()
                line.save()

            return_order.recalculate_totals()
            return_order.save()
            return return_order

    def update(self, instance, validated_data):
        lines_data = validated_data.pop("lines", None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        bill = instance.bill

        with transaction.atomic():
            if lines_data is not None:
                self._validate_return_lines(bill, lines_data, instance=instance)
                instance.lines.all().delete()
                for line_data in lines_data:
                    line = PurchaseReturnLine(return_order=instance, **line_data)
                    line.compute_amounts()
                    line.save()

            instance.recalculate_totals()
            instance.save()
            return instance
