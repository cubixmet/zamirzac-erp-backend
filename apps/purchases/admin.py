"""
Django Admin configuration for Procurement & Purchase models.
"""

from django.contrib import admin
from apps.purchases.models import (
    PurchaseBill,
    PurchaseBillLine,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReturn,
    PurchaseReturnLine,
)


class PurchaseOrderLineInline(admin.TabularInline):
    model = PurchaseOrderLine
    extra = 1
    fields = ("item", "description", "quantity", "unit_price", "discount_percentage", "tax_rate", "taxable_amount", "tax_amount", "line_total")


@admin.register(PurchaseOrder)
class PurchaseOrderAdmin(admin.ModelAdmin):
    list_display = ("code", "supplier", "order_date", "expected_delivery_date", "total_amount", "status", "branch")
    list_filter = ("status", "branch", "order_date")
    search_fields = ("code", "supplier__name")
    inlines = [PurchaseOrderLineInline]
    ordering = ("-order_date",)


class PurchaseBillLineInline(admin.TabularInline):
    model = PurchaseBillLine
    extra = 1
    fields = ("item", "description", "quantity", "unit_price", "discount_percentage", "tax_rate", "taxable_amount", "tax_amount", "line_total")


@admin.register(PurchaseBill)
class PurchaseBillAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "supplier",
        "supplier_bill_no",
        "bill_date",
        "due_date",
        "taxable_amount",
        "tax_amount",
        "total_amount",
        "paid_amount",
        "balance_amount",
        "payment_status",
    )
    list_filter = ("payment_status", "branch", "bill_date")
    search_fields = ("code", "supplier__name", "supplier_bill_no")
    inlines = [PurchaseBillLineInline]
    ordering = ("-bill_date",)


class PurchaseReturnLineInline(admin.TabularInline):
    model = PurchaseReturnLine
    extra = 1
    fields = ("item", "quantity", "unit_price", "tax_rate", "tax_amount", "line_total", "reason")


@admin.register(PurchaseReturn)
class PurchaseReturnAdmin(admin.ModelAdmin):
    list_display = ("code", "bill", "return_date", "total_amount", "status")
    list_filter = ("status", "return_date")
    search_fields = ("code", "bill__code")
    inlines = [PurchaseReturnLineInline]
