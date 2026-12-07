"""
Django Admin configuration for Sales & Quotation models.
"""

from django.contrib import admin
from apps.sales.models import (
    CustomerPayment,
    Lead,
    Quotation,
    QuotationLine,
    QuotationTemplate,
    QuotationTemplateLine,
    SalesFollowUp,
    SalesInvoice,
    SalesInvoiceLine,
    SalesOrder,
    SalesOrderLine,
    SalesReturn,
    SalesReturnLine,
)


class QuotationLineInline(admin.TabularInline):
    model = QuotationLine
    extra = 1
    fields = ("item", "description", "quantity", "unit_price", "discount_percentage", "tax_rate", "taxable_amount", "tax_amount", "line_total")


@admin.register(Quotation)
class QuotationAdmin(admin.ModelAdmin):
    list_display = ("code", "customer", "quotation_date", "valid_till", "total_amount", "status", "assigned_owner")
    list_filter = ("status", "branch", "quotation_date")
    search_fields = ("code", "customer__name", "terms", "notes")
    inlines = [QuotationLineInline]
    ordering = ("-quotation_date",)


class QuotationTemplateLineInline(admin.TabularInline):
    model = QuotationTemplateLine
    extra = 1
    fields = ("item", "description", "quantity", "unit_price", "discount_percentage", "tax_rate")


@admin.register(QuotationTemplate)
class QuotationTemplateAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "usage_count", "is_active")
    list_filter = ("is_active",)
    search_fields = ("code", "name", "description")
    inlines = [QuotationTemplateLineInline]


class SalesOrderLineInline(admin.TabularInline):
    model = SalesOrderLine
    extra = 1
    fields = ("item", "description", "quantity", "unit_price", "discount_percentage", "tax_rate", "taxable_amount", "tax_amount", "line_total")


@admin.register(SalesOrder)
class SalesOrderAdmin(admin.ModelAdmin):
    list_display = ("code", "customer", "order_date", "delivery_date", "total_amount", "status", "branch")
    list_filter = ("status", "branch", "order_date")
    search_fields = ("code", "customer__name")
    inlines = [SalesOrderLineInline]
    ordering = ("-order_date",)


class SalesInvoiceLineInline(admin.TabularInline):
    model = SalesInvoiceLine
    extra = 1
    fields = ("item", "description", "quantity", "unit_price", "discount_percentage", "tax_rate", "taxable_amount", "tax_amount", "line_total")


@admin.register(SalesInvoice)
class SalesInvoiceAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "customer",
        "invoice_date",
        "due_date",
        "taxable_amount",
        "tax_amount",
        "total_amount",
        "received_amount",
        "balance_amount",
        "status",
    )
    list_filter = ("status", "branch", "invoice_date")
    search_fields = ("code", "customer__name", "customer_po_ref")
    inlines = [SalesInvoiceLineInline]
    ordering = ("-invoice_date",)


class SalesReturnLineInline(admin.TabularInline):
    model = SalesReturnLine
    extra = 1
    fields = ("item", "quantity", "unit_price", "tax_rate", "tax_amount", "line_total", "reason")


@admin.register(SalesReturn)
class SalesReturnAdmin(admin.ModelAdmin):
    list_display = ("code", "invoice", "return_date", "total_amount", "status")
    list_filter = ("status", "return_date")
    search_fields = ("code", "invoice__code")
    inlines = [SalesReturnLineInline]


@admin.register(CustomerPayment)
class CustomerPaymentAdmin(admin.ModelAdmin):
    list_display = ("code", "customer", "invoice", "payment_date", "amount", "payment_mode", "reference_number", "status")
    list_filter = ("payment_mode", "status", "payment_date")
    search_fields = ("code", "customer__name", "reference_number", "invoice__code")
    ordering = ("-payment_date",)


@admin.register(Lead)
class LeadAdmin(admin.ModelAdmin):
    list_display = ("code", "org", "name", "lead_type", "city", "value", "stage", "owner", "created_at")
    list_filter = ("stage", "lead_type", "owner", "created_at")
    search_fields = ("code", "org", "name", "phone", "city")
    ordering = ("-created_at",)


@admin.register(SalesFollowUp)
class SalesFollowUpAdmin(admin.ModelAdmin):
    list_display = ("code", "customer", "contact", "scheduled_date", "follow_up_type", "assigned", "status")
    list_filter = ("status", "follow_up_type", "assigned", "scheduled_date")
    search_fields = ("code", "customer", "contact", "notes")
    ordering = ("-scheduled_date",)
