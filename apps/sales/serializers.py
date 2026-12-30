"""
Serializers for Quotations, Sales Orders, Sales Invoices, and Sales Returns.
Enforces strict server-side Decimal computations, GST splits, and return quantity limits.
"""

from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from django.db import transaction
from django.db.models import Q, Sum
from rest_framework import serializers

from apps.common.gst import gst_registered
from apps.core.models import Company
from apps.finance.models import JournalEntry
from apps.sales.models import (
    CreditNote,
    CustomerPayment,
    Lead,
    Quotation,
    QuotationLine,
    QuotationTemplate,
    QuotationTemplateLine,
    SalesAttachment,
    SalesFollowUp,
    SalesInvoice,
    SalesInvoiceLine,
    SalesOrder,
    SalesOrderLine,
    SalesReturn,
    SalesReturnLine,
    SalesSequence,
)

ROUNDING_TOLERANCE = Decimal("1.00")


def _validate_sales_line_amounts(attrs: dict, initial_data: Any = None, *, has_discount: bool = True) -> dict:
    """
    Validate commercial line bounds using Decimal arithmetic:
    - quantity > 0
    - unit_price >= 0
    - 0 <= discount_percentage <= 100 (when applicable)
    - 0 <= tax_rate <= 100 (allows 0% for Non-GST and multi-rate GST lines)
    - Optional client-supplied tax_amount/line_total checked within +/- 1.00 rounding tolerance
    """
    qty = attrs.get("quantity")
    if qty is not None and qty <= Decimal("0.0000"):
        raise serializers.ValidationError({"quantity": "Quantity must be greater than zero."})

    unit_price = attrs.get("unit_price")
    if unit_price is not None and unit_price < Decimal("0.00"):
        raise serializers.ValidationError({"unit_price": "Unit price cannot be negative."})

    discount_pct = Decimal("0.00")
    if has_discount and "discount_percentage" in attrs and attrs["discount_percentage"] is not None:
        discount_pct = attrs["discount_percentage"]
        if discount_pct < Decimal("0.00") or discount_pct > Decimal("100.00"):
            raise serializers.ValidationError(
                {"discount_percentage": "Discount percentage must be between 0 and 100."}
            )

    if not gst_registered():
        attrs["tax_rate"] = Decimal("0.00")
    tax_rate = attrs.get("tax_rate", Decimal("0.00"))
    if tax_rate is not None and (tax_rate < Decimal("0.00") or tax_rate > Decimal("100.00")):
        raise serializers.ValidationError({"tax_rate": "Tax rate must be between 0 and 100."})

    if isinstance(initial_data, dict) and qty is not None and unit_price is not None:
        gross = (qty * unit_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        disc = (gross * (discount_pct / Decimal("100.00"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        taxable = gross - disc
        expected_tax = (taxable * ((tax_rate or Decimal("0.00")) / Decimal("100.00"))).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        expected_total = taxable + expected_tax

        if initial_data.get("tax_amount") not in (None, ""):
            try:
                client_tax = Decimal(str(initial_data["tax_amount"]))
            except Exception as exc:
                raise serializers.ValidationError({"tax_amount": "Invalid decimal tax_amount."}) from exc
            if abs(client_tax - expected_tax) >= ROUNDING_TOLERANCE:
                raise serializers.ValidationError(
                    {"tax_amount": f"Submitted tax_amount ({client_tax}) diverges from calculated tax ({expected_tax})."}
                )

        if initial_data.get("line_total") not in (None, ""):
            try:
                client_total = Decimal(str(initial_data["line_total"]))
            except Exception as exc:
                raise serializers.ValidationError({"line_total": "Invalid decimal line_total."}) from exc
            if abs(client_total - expected_total) >= ROUNDING_TOLERANCE:
                raise serializers.ValidationError(
                    {"line_total": f"Submitted line_total ({client_total}) diverges from calculated total ({expected_total})."}
                )

    return attrs


class SalesLineValidationMixin:
    """Shared Decimal validation for sales line serializers (including nested ListSerializer children)."""

    has_discount = True

    def to_internal_value(self, data):
        raw_tax = data.get("tax_amount") if isinstance(data, dict) else None
        raw_total = data.get("line_total") if isinstance(data, dict) else None
        ret = super().to_internal_value(data)  # type: ignore[misc]
        if raw_tax not in (None, ""):
            ret["_client_tax_amount"] = raw_tax
        if raw_total not in (None, ""):
            ret["_client_line_total"] = raw_total
        return ret

    def validate(self, attrs):
        raw_tax = attrs.pop("_client_tax_amount", None)
        raw_total = attrs.pop("_client_line_total", None)
        return _validate_sales_line_amounts(
            attrs,
            {"tax_amount": raw_tax, "line_total": raw_total},
            has_discount=self.has_discount,
        )


class QuotationLineSerializer(SalesLineValidationMixin, serializers.ModelSerializer):
    """Serializes quotation item lines."""

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    hsn_code = serializers.CharField(source="item.hsn_code", read_only=True, default="")

    class Meta:
        model = QuotationLine
        fields = [
            "id",
            "item",
            "item_code",
            "item_name",
            "hsn_code",
            "description",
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


class QuotationSerializer(serializers.ModelSerializer):
    """Serializes quotations with nested lines and atomic total aggregation."""

    customer_name = serializers.CharField(source="customer.name", read_only=True)
    customer_gstin = serializers.CharField(source="customer.gstin", read_only=True)
    customer_address = serializers.CharField(source="customer.address", read_only=True)
    customer_email = serializers.CharField(source="customer.email", read_only=True)
    customer_phone = serializers.CharField(source="customer.phone", read_only=True)
    assigned_owner_name = serializers.CharField(source="assigned_owner.name", read_only=True)
    code = serializers.CharField(required=False, allow_blank=True)
    lines = QuotationLineSerializer(many=True, required=False)

    class Meta:
        model = Quotation
        fields = [
            "id",
            "uuid",
            "code",
            "customer",
            "customer_name",
            "customer_gstin",
            "customer_address",
            "customer_email",
            "customer_phone",
            "branch",
            "quotation_date",
            "valid_till",
            "status",
            "assigned_owner",
            "assigned_owner_name",
            "terms",
            "notes",
            "converted_to",
            "gross_amount",
            "discount_amount",
            "taxable_amount",
            "tax_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "total_amount",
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

    def get_linked_production_orders(self, obj):
        return [
            {
                "id": po.id,
                "code": po.code,
                "status": po.status,
                "planned_quantity": str(po.planned_quantity),
            }
            for po in obj.production_orders.all()[:10]
        ]

    def validate_code(self, value):
        if value:
            code = value.strip().upper()
            qs = Quotation.objects.filter(code=code)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    f"Quotation with code '{code}' already exists."
                )
            return code
        return value

    def _resolve_states(self, branch, customer):
        branch_state = None
        if branch and branch.state_code:
            branch_state = branch.state_code
        else:
            comp = Company.objects.first()
            if comp and comp.state_code:
                branch_state = comp.state_code

        customer_state = customer.state_code if customer else None
        return branch_state, customer_state

    def create(self, validated_data):
        lines_data = validated_data.pop("lines", [])
        code = validated_data.get("code")
        if not code:
            code = SalesSequence.next_code("QT")
            validated_data["code"] = code

        branch = validated_data.get("branch")
        customer = validated_data.get("customer")
        branch_state, customer_state = self._resolve_states(branch, customer)

        with transaction.atomic():
            quote = Quotation.objects.create(**validated_data)
            for line_data in lines_data:
                line = QuotationLine(quotation=quote, **line_data)
                line.compute_amounts(branch_state, customer_state)
                line.save()

            quote.recalculate_totals()
            quote.save()
            return quote

    def update(self, instance, validated_data):
        lines_data = validated_data.pop("lines", None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        branch_state, customer_state = self._resolve_states(
            instance.branch, instance.customer
        )

        with transaction.atomic():
            instance.save()
            if lines_data is not None:
                instance.lines.all().delete()
                for line_data in lines_data:
                    line = QuotationLine(quotation=instance, **line_data)
                    line.compute_amounts(branch_state, customer_state)
                    line.save()

            instance.recalculate_totals()
            instance.save()
            return instance


class SalesOrderLineSerializer(SalesLineValidationMixin, serializers.ModelSerializer):
    """Serializes sales order item lines."""

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    hsn_code = serializers.CharField(source="item.hsn_code", read_only=True, default="")

    class Meta:
        model = SalesOrderLine
        fields = [
            "id",
            "item",
            "item_code",
            "item_name",
            "hsn_code",
            "description",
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


class SalesOrderSerializer(serializers.ModelSerializer):
    """Serializes sales orders with nested lines."""

    customer_name = serializers.CharField(source="customer.name", read_only=True)
    code = serializers.CharField(required=False, allow_blank=True)
    handover_notes_count = serializers.SerializerMethodField()
    latest_handover_note = serializers.SerializerMethodField()
    linked_production_orders = serializers.SerializerMethodField()
    lines = SalesOrderLineSerializer(many=True, required=False)

    class Meta:
        model = SalesOrder
        fields = [
            "id",
            "uuid",
            "code",
            "customer",
            "customer_name",
            "quotation",
            "branch",
            "order_date",
            "delivery_date",
            "status",
            "notes",
            "handover_doc",
            "handover_notes_count",
            "latest_handover_note",
            "linked_production_orders",
            "gross_amount",
            "discount_amount",
            "taxable_amount",
            "tax_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "total_amount",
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

    def get_linked_production_orders(self, obj):
        return [
            {
                "id": po.id,
                "code": po.code,
                "status": po.status,
                "planned_quantity": str(po.planned_quantity),
            }
            for po in obj.production_orders.all()[:10]
        ]

    def validate_code(self, value):
        if value:
            code = value.strip().upper()
            qs = SalesOrder.objects.filter(code=code)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    f"Sales order with code '{code}' already exists."
                )
            return code
        return value

    def _resolve_states(self, branch, customer):
        branch_state = None
        if branch and branch.state_code:
            branch_state = branch.state_code
        else:
            comp = Company.objects.first()
            if comp and comp.state_code:
                branch_state = comp.state_code

        customer_state = customer.state_code if customer else None
        return branch_state, customer_state

    def create(self, validated_data):
        lines_data = validated_data.pop("lines", [])
        code = validated_data.get("code")
        if not code:
            code = SalesSequence.next_code("SO")
            validated_data["code"] = code

        branch = validated_data.get("branch")
        customer = validated_data.get("customer")
        branch_state, customer_state = self._resolve_states(branch, customer)

        with transaction.atomic():
            order = SalesOrder.objects.create(**validated_data)
            for line_data in lines_data:
                line = SalesOrderLine(order=order, **line_data)
                line.compute_amounts(branch_state, customer_state)
                line.save()

            order.recalculate_totals()
            order.save()
            return order

    def update(self, instance, validated_data):
        lines_data = validated_data.pop("lines", None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        branch_state, customer_state = self._resolve_states(
            instance.branch, instance.customer
        )

        with transaction.atomic():
            instance.save()
            if lines_data is not None:
                instance.lines.all().delete()
                for line_data in lines_data:
                    line = SalesOrderLine(order=instance, **line_data)
                    line.compute_amounts(branch_state, customer_state)
                    line.save()

            instance.recalculate_totals()
            instance.save()
            return instance


class SalesInvoiceLineSerializer(SalesLineValidationMixin, serializers.ModelSerializer):
    """Serializes sales invoice item lines."""

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    uom_code = serializers.CharField(source="item.uom.code", read_only=True, default="NOS")
    hsn_code = serializers.CharField(source="item.hsn_code", read_only=True, default="")
    reserve_box_code = serializers.CharField(source="reserve_box.code", read_only=True, default="")
    reserve_storage_location = serializers.CharField(source="reserve_box.storage_location", read_only=True, default="")

    class Meta:
        model = SalesInvoiceLine
        fields = [
            "id",
            "item",
            "item_code",
            "item_name",
            "uom_code",
            "hsn_code",
            "reserve_box",
            "reserve_box_code",
            "reserve_storage_location",
            "description",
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


class InvoicePaymentSerializer(serializers.ModelSerializer):
    bank_account_name = serializers.CharField(source="bank_account.name", read_only=True)

    class Meta:
        model = CustomerPayment
        fields = [
            "id",
            "code",
            "payment_date",
            "amount",
            "payment_mode",
            "bank_account",
            "bank_account_name",
            "reference_number",
            "status",
        ]


class SalesInvoiceSerializer(serializers.ModelSerializer):
    """
    Serializes Sales Invoices with payment calculations, balance tracking,
    and overpayment prevention.
    """

    customer_name = serializers.CharField(source="customer.name", read_only=True)
    customer_contact = serializers.CharField(
        source="customer.contact_person", read_only=True
    )
    customer_email = serializers.CharField(source="customer.email", read_only=True)
    customer_phone = serializers.CharField(source="customer.phone", read_only=True)
    customer_phone = serializers.CharField(source="customer.phone", read_only=True)
    customer_gstin = serializers.CharField(source="customer.gstin", read_only=True)
    customer_city = serializers.CharField(source="customer.city", read_only=True)
    customer_address = serializers.CharField(
        source="customer.address", read_only=True
    )
    transporter_name = serializers.CharField(
        source="transporter.name", read_only=True, default=""
    )
    quotation_code = serializers.CharField(
        source="quotation.code", read_only=True, default=""
    )
    code = serializers.CharField(required=False, allow_blank=True)
    round_off = serializers.DecimalField(
        max_digits=5, decimal_places=2, required=False, write_only=True
    )
    round_off_amount = serializers.SerializerMethodField()
    lines = SalesInvoiceLineSerializer(many=True, required=False)
    payments = InvoicePaymentSerializer(many=True, read_only=True)

    class Meta:
        model = SalesInvoice
        fields = [
            "id",
            "uuid",
            "code",
            "customer",
            "customer_name",
            "customer_contact",
            "customer_email",
            "customer_phone",
            "customer_phone",
            "customer_gstin",
            "customer_city",
            "customer_address",
            "sales_order",
            "quotation",
            "quotation_code",
            "branch",
            "customer_po_ref",
            "invoice_date",
            "due_date",
            "status",
            "salesperson",
            "order_source",
            "delivery_mode",
            "transporter",
            "transporter_name",
            "transport_name",
            "vehicle_number",
            "delivery_person",
            "delivery_person_phone",
            "delivery_date",
            "delivery_location",
            "tracking_ref",
            "ship_to_address",
            "payment_mode",
            "extra_field_5",
            "show_previous_balance",
            "previous_balance_snapshot",
            "gross_amount",
            "discount_amount",
            "taxable_amount",
            "tax_amount",
            "cgst_amount",
            "sgst_amount",
            "igst_amount",
            "total_amount",
            "received_amount",
            "balance_amount",
            "last_reminder_sent_at",
            "reminder_count",
            "is_non_gst",
            "round_off",
            "round_off_amount",
            "notes",
            "lines",
            "payments",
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
            "last_reminder_sent_at",
            "reminder_count",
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

    def get_linked_production_orders(self, obj):
        return [
            {
                "id": po.id,
                "code": po.code,
                "status": po.status,
                "planned_quantity": str(po.planned_quantity),
            }
            for po in obj.production_orders.all()[:10]
        ]

    def validate_code(self, value):
        if value:
            code = value.strip().upper()
            qs = SalesInvoice.objects.filter(code=code)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    f"Sales invoice with code '{code}' already exists."
                )
            return code
        return value

    def validate(self, attrs):
        rec = attrs.get(
            "received_amount",
            getattr(self.instance, "received_amount", Decimal("0.00")),
        )
        if rec < Decimal("0.00"):
            raise serializers.ValidationError(
                {"received_amount": "Received amount cannot be negative."}
            )

        request = self.context.get("request")
        from apps.core.non_gst import request_in_non_gst_mode

        in_non_gst = bool(request and request_in_non_gst_mode(request))
        requested_non_gst = attrs.get(
            "is_non_gst",
            getattr(self.instance, "is_non_gst", False) if self.instance else False,
        )

        if requested_non_gst and not in_non_gst:
            raise serializers.ValidationError(
                {
                    "is_non_gst": "Non-GST bills can only be created or edited while Non-GST Mode is active."
                }
            )

        if in_non_gst:
            # Force Non-GST categorization and zero tax while mode is active.
            attrs["is_non_gst"] = True
        elif "is_non_gst" not in attrs and not self.instance:
            attrs["is_non_gst"] = False

        return attrs

    def _resolve_states(self, branch, customer):
        branch_state = None
        if branch and branch.state_code:
            branch_state = branch.state_code
        else:
            comp = Company.objects.first()
            if comp and comp.state_code:
                branch_state = comp.state_code

        customer_state = customer.state_code if customer else None
        return branch_state, customer_state

    def _prepare_line_data(self, line_data, *, is_non_gst: bool):
        data = dict(line_data)
        if is_non_gst:
            data["tax_rate"] = Decimal("0.00")
        return data

    def get_round_off_amount(self, obj: SalesInvoice) -> str:
        exact_total = (obj.taxable_amount or Decimal("0.00")) + (obj.tax_amount or Decimal("0.00"))
        diff = (obj.total_amount or Decimal("0.00")) - exact_total
        return f"{diff:.2f}"

    def validate_round_off(self, value):
        if value is not None and abs(value) >= ROUNDING_TOLERANCE:
            raise serializers.ValidationError(
                "Round-off adjustment must be strictly less than 1.00 rupee."
            )
        return value

    def _apply_round_off_and_validate(
        self,
        invoice: SalesInvoice,
        round_off: Decimal | None,
        *,
        prev_round_off: Decimal = Decimal("0.00"),
    ) -> None:
        exact_total = invoice.total_amount or Decimal("0.00")
        nearest_rupee = exact_total.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        if round_off is not None:
            adj = round_off
        elif (
            exact_total != nearest_rupee
            and invoice.received_amount == nearest_rupee
            and abs(invoice.received_amount - exact_total) < ROUNDING_TOLERANCE
        ):
            # Auto-derive nearest-rupee round-off when frontend sends collected rounded total
            adj = nearest_rupee - exact_total
        else:
            adj = prev_round_off

        if adj != Decimal("0.00") and abs(adj) >= ROUNDING_TOLERANCE:
            raise serializers.ValidationError(
                {"round_off": "Round-off adjustment must be strictly less than 1.00 rupee."}
            )

        invoice.total_amount = max(Decimal("0.00"), exact_total + adj)
        received = invoice.received_amount or Decimal("0.00")
        invoice.balance_amount = max(Decimal("0.00"), invoice.total_amount - received)
        if received >= invoice.total_amount and invoice.total_amount > Decimal("0.00"):
            invoice.status = "Paid"
        elif received > Decimal("0.00"):
            invoice.status = "Partial"

        if received > invoice.total_amount:
            raise serializers.ValidationError(
                {
                    "received_amount": (
                        f"Received amount ({received}) cannot exceed "
                        f"total invoice amount ({invoice.total_amount})."
                    )
                }
            )

    def create(self, validated_data):
        lines_data = validated_data.pop("lines", [])
        round_off = validated_data.pop("round_off", None)
        is_non_gst = bool(validated_data.get("is_non_gst", False))
        code = validated_data.get("code")
        if not code:
            code = SalesSequence.next_code(
                "NG" if is_non_gst else "INV",
                doc_date=validated_data.get("invoice_date"),
                monthly=True,
            )
            validated_data["code"] = code

        branch = validated_data.get("branch")
        customer = validated_data.get("customer")
        branch_state, customer_state = self._resolve_states(branch, customer)

        with transaction.atomic():
            if "previous_balance_snapshot" not in validated_data and customer is not None:
                from django.db.models import Sum

                prev_bal = (
                    SalesInvoice.objects.filter(
                        customer=customer,
                        is_non_gst=is_non_gst,
                        balance_amount__gt=Decimal("0.00"),
                    ).aggregate(total=Sum("balance_amount"))["total"]
                    or Decimal("0.00")
                )
                validated_data["previous_balance_snapshot"] = prev_bal
            invoice = SalesInvoice.objects.create(**validated_data)
            for line_data in lines_data:
                prepared = self._prepare_line_data(line_data, is_non_gst=is_non_gst)
                line = SalesInvoiceLine(invoice=invoice, **prepared)
                line.compute_amounts(branch_state, customer_state)
                line.save()

            invoice.recalculate_totals()
            self._apply_round_off_and_validate(invoice, round_off)
            invoice.save()
            return invoice

    def update(self, instance, validated_data):
        lines_data = validated_data.pop("lines", None)
        round_off = validated_data.pop("round_off", None)
        # Never flip GST ↔ Non-GST after creation.
        validated_data.pop("is_non_gst", None)

        with transaction.atomic():
            locked_instance = SalesInvoice.objects.select_for_update().get(pk=instance.pk)
            is_non_gst = bool(locked_instance.is_non_gst)
            prev_exact = (locked_instance.taxable_amount or Decimal("0.00")) + (
                locked_instance.tax_amount or Decimal("0.00")
            )
            prev_round_off = (
                (locked_instance.total_amount or Decimal("0.00")) - prev_exact
                if lines_data is None
                else Decimal("0.00")
            )

            if lines_data is not None:
                has_gl = JournalEntry.objects.filter(
                    Q(source_document_type="SalesInvoice", source_document_id=locked_instance.id)
                    | Q(idempotency_key=f"SALES-INV-{locked_instance.id}")
                ).exists()
                is_paid_or_posted = (
                    has_gl
                    or locked_instance.status in ["Paid", "Partial", "Cancelled"]
                    or (locked_instance.received_amount or Decimal("0.00")) > Decimal("0.00")
                )
                if is_paid_or_posted:
                    raise serializers.ValidationError(
                        {
                            "lines": (
                                "Cannot modify line items on a posted, paid, or cancelled sales invoice. "
                                "Please issue a Credit Note or Sales Return instead."
                            )
                        }
                    )

            for attr, value in validated_data.items():
                setattr(locked_instance, attr, value)

            branch_state, customer_state = self._resolve_states(
                locked_instance.branch, locked_instance.customer
            )

            locked_instance.save()
            if lines_data is not None:
                locked_instance.lines.all().delete()
                for line_data in lines_data:
                    prepared = self._prepare_line_data(line_data, is_non_gst=is_non_gst)
                    line = SalesInvoiceLine(invoice=locked_instance, **prepared)
                    line.compute_amounts(branch_state, customer_state)
                    line.save()

            locked_instance.recalculate_totals()
            self._apply_round_off_and_validate(
                locked_instance, round_off, prev_round_off=prev_round_off
            )
            locked_instance.save()
            return locked_instance


class SalesReturnLineSerializer(SalesLineValidationMixin, serializers.ModelSerializer):
    """Serializes sales return item lines."""

    has_discount = False
    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)
    hsn_code = serializers.CharField(source="item.hsn_code", read_only=True, default="")

    class Meta:
        model = SalesReturnLine
        fields = [
            "id",
            "item",
            "item_code",
            "item_name",
            "hsn_code",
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


class SalesReturnSerializer(serializers.ModelSerializer):
    """
    Serializes Sales Returns and strictly validates returnable quantities against the original invoice.
    """

    invoice_code = serializers.CharField(source="invoice.code", read_only=True)
    customer_name = serializers.CharField(
        source="invoice.customer.name", read_only=True
    )
    code = serializers.CharField(required=False, allow_blank=True)
    lines = SalesReturnLineSerializer(many=True, required=False)

    class Meta:
        model = SalesReturn
        fields = [
            "id",
            "uuid",
            "code",
            "invoice",
            "invoice_code",
            "customer_name",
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

    def get_linked_production_orders(self, obj):
        return [
            {
                "id": po.id,
                "code": po.code,
                "status": po.status,
                "planned_quantity": str(po.planned_quantity),
            }
            for po in obj.production_orders.all()[:10]
        ]

    def validate_code(self, value):
        if value:
            code = value.strip().upper()
            qs = SalesReturn.objects.filter(code=code)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    f"Sales return with code '{code}' already exists."
                )
            return code
        return value

    def validate(self, attrs):
        invoice = attrs.get("invoice", getattr(self.instance, "invoice", None))
        if not invoice:
            raise serializers.ValidationError(
                {"invoice": "Original sales invoice is required."}
            )

        if invoice.status == "Draft":
            raise serializers.ValidationError(
                {
                    "invoice": "Cannot create returns against a Draft invoice. Invoice must be confirmed or active."
                }
            )

        return attrs

    def _validate_return_lines(self, invoice, lines_data, instance=None):
        active_statuses = ["Pending", "Approved"]

        for line_data in lines_data:
            item = line_data["item"]
            qty = line_data["quantity"]

            if qty <= Decimal("0.0000"):
                raise serializers.ValidationError(
                    {
                        "lines": f"Return quantity for item {item.code} must be strictly greater than zero."
                    }
                )

            inv_lines = invoice.lines.filter(item=item)
            if not inv_lines.exists():
                raise serializers.ValidationError(
                    {
                        "lines": f"Item {item.code} ({item.name}) was not invoiced on {invoice.code}."
                    }
                )

            invoiced_qty = inv_lines.aggregate(t=Sum("quantity"))["t"] or Decimal(
                "0.00"
            )

            existing_returns_qs = SalesReturnLine.objects.filter(
                return_order__invoice=invoice,
                item=item,
                return_order__status__in=active_statuses,
            )
            if instance:
                existing_returns_qs = existing_returns_qs.exclude(return_order=instance)

            previously_returned = existing_returns_qs.aggregate(t=Sum("quantity"))[
                "t"
            ] or Decimal("0.00")
            remaining = invoiced_qty - previously_returned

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
            code = SalesSequence.next_code("SR")
            validated_data["code"] = code

        invoice = validated_data["invoice"]

        with transaction.atomic():
            self._validate_return_lines(invoice, lines_data)
            return_order = SalesReturn.objects.create(**validated_data)

            for line_data in lines_data:
                line = SalesReturnLine(return_order=return_order, **line_data)
                line.compute_amounts()
                line.save()

            return_order.recalculate_totals()
            return_order.save()
            return return_order

    def update(self, instance, validated_data):
        lines_data = validated_data.pop("lines", None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        invoice = instance.invoice

        with transaction.atomic():
            if lines_data is not None:
                self._validate_return_lines(invoice, lines_data, instance=instance)
                instance.lines.all().delete()
                for line_data in lines_data:
                    line = SalesReturnLine(return_order=instance, **line_data)
                    line.compute_amounts()
                    line.save()

            instance.recalculate_totals()
            instance.save()
            return instance


class CustomerPaymentSerializer(serializers.ModelSerializer):
    """Serializes customer payment receipts against invoices."""

    customer_name = serializers.CharField(source="customer.name", read_only=True)
    invoice_code = serializers.CharField(source="invoice.code", read_only=True)
    bank_account_name = serializers.CharField(source="bank_account.name", read_only=True)
    code = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = CustomerPayment
        fields = [
            "id",
            "code",
            "customer",
            "customer_name",
            "invoice",
            "invoice_code",
            "payment_date",
            "amount",
            "payment_mode",
            "bank_account",
            "bank_account_name",
            "reference_number",
            "status",
            "notes",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate(self, attrs):
        amount = attrs.get("amount", getattr(self.instance, "amount", None))
        invoice = attrs.get("invoice", getattr(self.instance, "invoice", None))
        customer = attrs.get("customer", getattr(self.instance, "customer", None))
        if amount is not None and amount <= Decimal("0.00"):
            raise serializers.ValidationError({"amount": "Payment amount must be greater than zero."})
        if invoice and customer and invoice.customer_id != customer.id:
            raise serializers.ValidationError(
                {"invoice": "Selected invoice does not belong to this customer."}
            )
        # Only check outstanding balance when allocating directly to an invoice (unallocated advances have invoice=None).
        if invoice and amount is not None:
            inv_total = invoice.total_amount or Decimal("0.00")
            inv_received = invoice.received_amount or Decimal("0.00")
            if (
                self.instance
                and self.instance.status == "Cleared"
                and self.instance.invoice_id == invoice.id
            ):
                inv_received = max(
                    Decimal("0.00"), inv_received - (self.instance.amount or Decimal("0.00"))
                )
            outstanding = max(Decimal("0.00"), inv_total - inv_received)
            if amount > outstanding:
                raise serializers.ValidationError(
                    {"amount": f"Payment amount ({amount}) cannot exceed remaining balance ({outstanding})."}
                )
        return attrs

    @staticmethod
    def _get_adjusted_credits(inv: SalesInvoice) -> Decimal:
        return (
            inv.credit_notes.filter(status="Adjusted").aggregate(
                t=Sum("adjusted_amount")
            )["t"]
            or Decimal("0.00")
        )

    @staticmethod
    def sync_invoice_receipt_totals(inv: SalesInvoice, new_received: Decimal) -> None:
        adjusted = CustomerPaymentSerializer._get_adjusted_credits(inv)
        inv.received_amount = max(Decimal("0.00"), new_received)
        inv.balance_amount = max(
            Decimal("0.00"),
            (inv.total_amount or Decimal("0.00")) - inv.received_amount - adjusted,
        )
        settled = inv.received_amount + adjusted
        if inv.balance_amount == Decimal("0.00") and (inv.total_amount or Decimal("0.00")) > Decimal("0.00"):
            inv.status = "Paid"
        elif settled > Decimal("0.00"):
            inv.status = "Partial"
        elif inv.status in ("Paid", "Partial"):
            inv.status = "Pending"
        inv.save(update_fields=["received_amount", "balance_amount", "status", "updated_at"])

    def _apply_cleared_payment_to_invoice(self, inv: SalesInvoice, amount: Decimal) -> None:
        adjusted = self._get_adjusted_credits(inv)
        outstanding = max(
            Decimal("0.00"),
            (inv.total_amount or Decimal("0.00")) - (inv.received_amount or Decimal("0.00")) - adjusted,
        )
        if amount > outstanding:
            raise serializers.ValidationError(
                {"amount": f"Payment amount ({amount}) cannot exceed remaining balance ({outstanding})."}
            )
        self.sync_invoice_receipt_totals(
            inv, (inv.received_amount or Decimal("0.00")) + amount
        )

    def create(self, validated_data):
        code = validated_data.get("code")
        if not code:
            code = SalesSequence.next_code("RCPT")
            validated_data["code"] = code

        with transaction.atomic():
            target_invoice = validated_data.get("invoice")
            locked_inv = (
                SalesInvoice.objects.select_for_update().get(pk=target_invoice.pk)
                if target_invoice
                else None
            )
            payment = super().create(validated_data)
            if locked_inv and payment.status == "Cleared":
                self._apply_cleared_payment_to_invoice(locked_inv, payment.amount)
            return payment

    def update(self, instance, validated_data):
        with transaction.atomic():
            locked_payment = CustomerPayment.objects.select_for_update().get(pk=instance.pk)
            prev_status = locked_payment.status
            prev_amount = locked_payment.amount or Decimal("0.00")
            prev_invoice_id = locked_payment.invoice_id

            target_invoice = validated_data.get("invoice", locked_payment.invoice)
            target_invoice_id = target_invoice.pk if target_invoice else None

            inv_ids = sorted({iid for iid in (prev_invoice_id, target_invoice_id) if iid})
            locked_invoices = {
                inv.id: inv
                for inv in SalesInvoice.objects.select_for_update().filter(pk__in=inv_ids).order_by("pk")
            }

            has_gl = JournalEntry.objects.filter(
                Q(source_document_type="CustomerPayment", source_document_id=locked_payment.id)
                | Q(idempotency_key=f"CUST-PAY-{locked_payment.id}")
            ).exists()
            new_amount = validated_data.get("amount", prev_amount)
            new_status = validated_data.get("status", prev_status)
            new_customer = validated_data.get("customer", locked_payment.customer)
            is_financial_change = (
                new_amount != prev_amount
                or target_invoice_id != prev_invoice_id
                or new_status != prev_status
                or (new_customer.id if new_customer else None) != locked_payment.customer_id
            )
            if has_gl and is_financial_change:
                raise serializers.ValidationError(
                    {
                        "detail": (
                            "Cannot modify financial fields on a customer payment already posted to the General Ledger."
                        )
                    }
                )

            if prev_invoice_id and prev_status == "Cleared":
                prev_inv = locked_invoices[prev_invoice_id]
                self.sync_invoice_receipt_totals(
                    prev_inv,
                    max(Decimal("0.00"), (prev_inv.received_amount or Decimal("0.00")) - prev_amount),
                )

            updated_payment = super().update(locked_payment, validated_data)
            if target_invoice_id and updated_payment.status == "Cleared":
                self._apply_cleared_payment_to_invoice(
                    locked_invoices[target_invoice_id], updated_payment.amount
                )
            return updated_payment


class CreditNoteSerializer(serializers.ModelSerializer):
    """Serializes credit notes issued to customers."""

    customer_name = serializers.CharField(source="customer.name", read_only=True)
    invoice_code = serializers.CharField(source="invoice.code", read_only=True)
    sales_return_code = serializers.CharField(source="sales_return.code", read_only=True)
    code = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = CreditNote
        fields = [
            "id",
            "code",
            "customer",
            "customer_name",
            "invoice",
            "invoice_code",
            "sales_return",
            "sales_return_code",
            "note_date",
            "amount",
            "adjusted_amount",
            "status",
            "reason",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def create(self, validated_data):
        code = validated_data.get("code")
        if not code:
            code = SalesSequence.next_code("CN")
            validated_data["code"] = code
        return super().create(validated_data)


class SalesAttachmentSerializer(serializers.ModelSerializer):
    """Serializes files and delivery proofs linked to sales."""

    customer_name = serializers.CharField(source="customer.name", read_only=True)
    invoice_code = serializers.CharField(source="invoice.code", read_only=True)
    quotation_code = serializers.CharField(source="quotation.code", read_only=True)
    code = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = SalesAttachment

        fields = [
            "id",
            "code",
            "name",
            "file_type",
            "file_size",
            "category",
            "customer",
            "customer_name",
            "invoice",
            "invoice_code",
            "quotation",
            "quotation_code",
            "record_ref",
            "uploaded_by",
            "created_at",
        ]
        read_only_fields = ["id", "created_at"]

    def create(self, validated_data):
        code = validated_data.get("code")
        if not code:
            code = SalesSequence.next_code("ATT")
            validated_data["code"] = code
        return super().create(validated_data)


class LeadSerializer(serializers.ModelSerializer):
    """
    Serializes CRM Leads for pipeline Kanban and detail sheet.
    Maps directly to frontend Lead contract in src/data/sales.ts.
    """

    id = serializers.CharField(source="code", read_only=True)
    backend_id = serializers.IntegerField(source="id", read_only=True)
    type = serializers.CharField(source="lead_type", required=False)
    created = serializers.SerializerMethodField()
    customer_name = serializers.CharField(source="customer.name", read_only=True)

    class Meta:
        model = Lead
        fields = [
            "id",
            "backend_id",
            "code",
            "name",
            "org",
            "type",
            "lead_type",
            "phone",
            "city",
            "value",
            "stage",
            "owner",
            "source",
            "customer",
            "customer_name",
            "created",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["code", "created_at", "updated_at"]

    def get_created(self, obj):
        return obj.created_at.strftime("%d %b %Y") if obj.created_at else ""

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        if "type" in data and "lead_type" not in data:
            data["lead_type"] = data["type"]
        return super().to_internal_value(data)

    def create(self, validated_data):
        code = validated_data.get("code")
        if not code:
            code = SalesSequence.next_code("LD")
            validated_data["code"] = code
        return super().create(validated_data)


class SalesFollowUpSerializer(serializers.ModelSerializer):
    """
    Serializes CRM Follow-up tasks.
    Maps directly to frontend FollowUp contract in src/data/sales.ts.
    """

    id = serializers.CharField(source="code", read_only=True)
    backend_id = serializers.IntegerField(source="id", read_only=True)
    type = serializers.CharField(source="follow_up_type", required=False)
    iso = serializers.DateField(source="scheduled_date", required=False)
    date = serializers.SerializerMethodField()
    quotation_code = serializers.CharField(source="quotation.code", read_only=True, default="")
    is_overdue = serializers.SerializerMethodField()

    class Meta:
        model = SalesFollowUp
        fields = [
            "id",
            "backend_id",
            "code",
            "customer",
            "lead",
            "quotation",
            "quotation_code",
            "contact",
            "contact_phone",
            "scheduled_date",
            "scheduled_time",
            "reminder_sent",
            "iso",
            "date",
            "type",
            "follow_up_type",
            "assigned",
            "notes",
            "status",
            "is_overdue",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["code", "created_at", "updated_at"]

    def get_date(self, obj):
        return obj.scheduled_date.strftime("%d %b %Y") if obj.scheduled_date else ""

    def get_is_overdue(self, obj) -> bool:
        return obj.is_due_now()

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        if "type" in data and "follow_up_type" not in data:
            data["follow_up_type"] = data["type"]
        if "iso" in data and "scheduled_date" not in data:
            data["scheduled_date"] = data["iso"]
        return super().to_internal_value(data)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        contact = attrs.get("contact") if "contact" in attrs else (self.instance.contact if self.instance else "")
        contact_phone = attrs.get("contact_phone") if "contact_phone" in attrs else (self.instance.contact_phone if self.instance else "")
        if self.instance is None:
            if not str(contact or "").strip():
                raise serializers.ValidationError({"contact": "Contact person name is required."})
            if not str(contact_phone or "").strip():
                raise serializers.ValidationError({"contact_phone": "Contact phone number is required."})
        else:
            if "contact" in attrs and not str(attrs.get("contact") or "").strip():
                raise serializers.ValidationError({"contact": "Contact person name cannot be empty."})
            if "contact_phone" in attrs and not str(attrs.get("contact_phone") or "").strip():
                raise serializers.ValidationError({"contact_phone": "Contact phone number cannot be empty."})
        return attrs

    def create(self, validated_data):
        code = validated_data.get("code")
        if not code:
            code = SalesSequence.next_code("FU")
            validated_data["code"] = code
        return super().create(validated_data)


class QuotationTemplateLineSerializer(serializers.ModelSerializer):
    """Serializes item lines within a QuotationTemplate."""

    item_code = serializers.CharField(source="item.code", read_only=True)
    item_name = serializers.CharField(source="item.name", read_only=True)

    class Meta:
        model = QuotationTemplateLine
        fields = [
            "id",
            "item",
            "item_code",
            "item_name",
            "description",
            "quantity",
            "unit_price",
            "discount_percentage",
            "tax_rate",
        ]


class QuotationTemplateSerializer(serializers.ModelSerializer):
    """Serializes reusable quotation templates with nested catalog item lines."""

    code = serializers.CharField(required=False, allow_blank=True)
    lines = QuotationTemplateLineSerializer(many=True, required=False)

    class Meta:
        model = QuotationTemplate
        fields = [
            "id",
            "uuid",
            "code",
            "name",
            "description",
            "default_terms",
            "usage_count",
            "is_active",
            "lines",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]

    def create(self, validated_data):
        lines_data = validated_data.pop("lines", [])
        if not validated_data.get("code"):
            validated_data["code"] = SalesSequence.next_code("QTP")
        with transaction.atomic():
            tpl = QuotationTemplate.objects.create(**validated_data)
            for ld in lines_data:
                QuotationTemplateLine.objects.create(template=tpl, **ld)
            return tpl

    def update(self, instance, validated_data):
        lines_data = validated_data.pop("lines", None)
        for attr, val in validated_data.items():
            setattr(instance, attr, val)
        with transaction.atomic():
            instance.save()
            if lines_data is not None:
                instance.lines.all().delete()
                for ld in lines_data:
                    QuotationTemplateLine.objects.create(template=instance, **ld)
            return instance

