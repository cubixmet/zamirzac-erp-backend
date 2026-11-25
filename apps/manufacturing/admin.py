"""
Django admin registrations for Manufacturing application.
"""

from django.contrib import admin

from apps.manufacturing.models import (
    ManufacturingSequence,
    ProductionOrder,
    ProductionOrderLine,
)


class ProductionOrderLineInline(admin.TabularInline):
    model = ProductionOrderLine
    extra = 0


@admin.register(ProductionOrder)
class ProductionOrderAdmin(admin.ModelAdmin):
    list_display = [
        "code",
        "product",
        "planned_quantity",
        "produced_quantity",
        "order_date",
        "batch_number",
        "status",
    ]
    list_filter = ["status", "order_date"]
    search_fields = ["code", "batch_number", "product__name", "product__code"]
    inlines = [ProductionOrderLineInline]


@admin.register(ManufacturingSequence)
class ManufacturingSequenceAdmin(admin.ModelAdmin):
    list_display = ["prefix", "last_number"]
