"""
Django Admin configuration for Parties (Customers, Suppliers, Transporters).
"""

from django.contrib import admin
from apps.parties.models import Customer, CustomerGroup, Supplier, Transporter


@admin.register(CustomerGroup)
class CustomerGroupAdmin(admin.ModelAdmin):
    list_display = ("name", "price_list", "payment_terms", "is_active", "created_at")
    list_filter = ("payment_terms", "is_active")
    search_fields = ("name", "price_list")
    ordering = ("name",)


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "name",
        "customer_type",
        "contact_person",
        "phone",
        "email",
        "city",
        "gstin",
        "credit_limit",
        "status",
    )
    list_filter = ("customer_type", "status", "city")
    search_fields = ("code", "name", "contact_person", "phone", "email", "gstin")
    ordering = ("code",)


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "name",
        "category",
        "contact_person",
        "phone",
        "email",
        "city",
        "gstin",
        "payment_terms",
        "rating",
        "status",
    )
    list_filter = ("payment_terms", "status", "category")
    search_fields = ("code", "name", "contact_person", "phone", "gstin")
    ordering = ("code",)


@admin.register(Transporter)
class TransporterAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "contact_person", "phone", "gstin", "vehicle_types", "status")
    list_filter = ("status",)
    search_fields = ("code", "name", "contact_person", "phone")
