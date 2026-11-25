"""
Django Admin configuration for Catalog and Inventory models.
"""

from django.contrib import admin
from apps.catalog.models import (
    BillOfMaterials,
    BOMLine,
    Category,
    Item,
    StockMovement,
    UnitOfMeasure,
    WarehouseStock,
)


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "parent", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}


@admin.register(UnitOfMeasure)
class UnitOfMeasureAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "is_active")
    list_filter = ("is_active",)
    search_fields = ("code", "name")


@admin.register(Item)
class ItemAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "name",
        "item_type",
        "category",
        "uom",
        "purchase_price",
        "selling_price",
        "default_tax_rate",
        "status",
    )
    list_filter = ("item_type", "status", "category", "default_tax_rate")
    search_fields = ("code", "name", "category__name")
    ordering = ("code",)


class BOMLineInline(admin.TabularInline):
    model = BOMLine
    extra = 1
    fields = ("component_item", "quantity", "wastage_percentage", "notes")


@admin.register(BillOfMaterials)
class BillOfMaterialsAdmin(admin.ModelAdmin):
    list_display = ("code", "finished_good", "version", "output_quantity", "labour_cost", "status")
    list_filter = ("status", "version")
    search_fields = ("code", "finished_good__name", "finished_good__code")
    inlines = [BOMLineInline]


@admin.register(WarehouseStock)
class WarehouseStockAdmin(admin.ModelAdmin):
    list_display = ("item", "branch", "quantity", "last_movement_at", "updated_at")
    list_filter = ("branch",)
    search_fields = ("item__name", "item__code")


@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "item",
        "branch",
        "movement_type",
        "direction",
        "quantity",
        "unit_cost",
        "reference_document",
    )
    list_filter = ("movement_type", "direction", "branch")
    search_fields = ("item__name", "item__code", "reference_document")
    readonly_fields = (
        "item",
        "branch",
        "movement_type",
        "direction",
        "quantity",
        "unit_cost",
        "reference_document",
        "notes",
        "created_by",
        "created_at",
    )

    def has_add_permission(self, request):
        return False
