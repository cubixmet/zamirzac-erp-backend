"""Whether this ERP belongs to a GST-registered business (GST_REGISTERED in .env)."""

from django.conf import settings


def gst_registered() -> bool:
    """
    False for a business without a GSTIN. It must not charge GST on sales or issue tax
    invoices, and GST paid to suppliers is a cost because it cannot be claimed back.
    """
    return bool(getattr(settings, "GST_REGISTERED", True))


def sales_invoice_title(invoice) -> str:
    """Heading for a sales invoice: only a GST-registered seller issues a Tax Invoice."""
    return "Tax Invoice" if gst_registered() and not invoice.is_non_gst else "Invoice"
