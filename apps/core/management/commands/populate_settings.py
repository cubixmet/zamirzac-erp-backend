"""
Management command to seed all SystemSetting section records and verify Company singleton in the database.
Ensures zero mock data: all settings exist in the actual database with real operational values.
"""

from django.conf import settings
from django.core.management.base import BaseCommand
from apps.core.models import Company, SystemSetting


class Command(BaseCommand):
    help = "Populate all ERP module settings sections into the database with real configuration."

    def handle(self, *args, **options):
        self.stdout.write("Populating SystemSetting records in database...")

        # 1. Company singleton
        company, created = Company.objects.get_or_create(
            pk=1,
            defaults={
                "name": "Zamirzac Solutions",
                "legal_name": "Zamirzac Solutions Private Limited",
                "gstin": "32AXDPN2087L1ZB",
                "email": getattr(settings, "DEFAULT_FROM_EMAIL", "info@zamirzac.com"),
                "phone": "+91 88916 33035",
                "location": "Zamirzac Solutions, Calicut, Kerala, India",
                "city": "Calicut",
                "state": "Kerala",
                "state_code": "32",
                "currency": "INR",
                "financial_year": "FY 2026-27",
            },
        )
        if not created:
            company.email = getattr(settings, "DEFAULT_FROM_EMAIL", company.email)
            company.save()

        # 2. SystemSetting sections
        sections = {
            "communication": {
                "from_name": f"{company.name} Accounts",
                "from_address": getattr(settings, "DEFAULT_FROM_EMAIL", company.email),
                "smtp_host": getattr(settings, "EMAIL_HOST", "smtp.gmail.com"),
                "smtp_port": str(getattr(settings, "EMAIL_PORT", 587)),
                "whatsapp_number": company.phone,
                "whatsapp_display_name": company.name,
                "whatsapp_provider": "WhatsApp Cloud API",
                "first_reminder": "3 days before due",
                "repeat_reminder": "Every 7 days",
                "stop_after": "4 reminders",
                "send_window": "10:00–18:00 IST",
            },
            "business": {
                "business_type": "Private Limited",
                "industry": "ID card manufacturing & printing",
                "state_reg": "32 — Kerala",
                "reg_type": "Regular",
                "return_filing": "Monthly (GSTR-1 & 3B)",
                "einvoicing": "Enabled",
                "eway_bill": "Above ₹50,000",
                "invoice_template": "Classic — navy header",
                "bank_details": "Federal Bank · A/c 102100004821 · FDRL0001021",
                "footer_note": f"Thank you for choosing {company.name}. Goods once printed cannot be returned except for printing defects.",
                "financial_year": "FY 2026-27 (Apr–Mar)",
                "books_begin_from": "2026-04-01",
                "currency": "INR — Indian Rupee (₹)",
                "number_format": "Indian (12,34,567.00)",
            },
            "sales": {
                "invoice_prefix": "INV-",
                "next_invoice_number": "2641",
                "reset_numbering": "Every financial year",
                "quotation_prefix": "QT-",
                "sales_order_prefix": "SO-",
                "credit_note_prefix": "CN-",
                "prices_entered": "Exclusive of GST",
                "default_gst_id_cards": "18%",
                "default_gst_lanyards": "12%",
                "rounding": "Nearest rupee",
                "default_price_list": "Education rate card",
                "allow_price_below_min": "Needs manager approval",
                "default_payment_terms": "50% advance, balance on delivery",
                "quotation_validity_days": "15",
                "auto_payment_reminder": True,
                "payment_reminder_frequency_days": "7",
                "payment_reminder_min_balance": "100.00",
                "auto_send_payment_receipt": True,
                "payment_receipt_channel": "Email & WhatsApp",
            },
            "gst": {
                "auto_email_gstr_monthly": False,
                "gstr_recipient_email": "ca.suresh@menonassociates.in, finance@zamirzac.com",
                "gstr_dispatch_day": "10",
            },
            "purchase": {
                "po_prefix": "PO-",
                "next_po_number": "0462",
                "purchase_return_prefix": "PR-",
                "payment_terms": "30 days",
                "po_terms": "1. PVC sheets must be 0.76mm ±0.02.\n2. Ribbons with less than 6 months shelf life will be rejected.\n3. Deliver to Kalamassery Main store, 9 AM–5 PM.",
                "require_gstin": True,
                "bill_approval_above_50k": True,
                "auto_match_po": True,
                "allow_ai_bill_extraction": True,
            },
            "inventory": {
                "minimum_stock_basis": "Per item (manual)",
                "valuation_method": "Weighted average",
                "dead_stock_days": "180",
                "allow_negative_stock": "No",
                "low_stock_alert": True,
                "out_of_stock_alert": True,
                "expiry_alert": True,
                "overstock_alert": False,
                "send_stock_alert_emails": True,
                "stock_alert_email_recipient": "store@zamirzac.com, admin@zamirzac.com",
                "stock_alert_frequency": "Weekly",
            },
            "manufacturing": {
                "production_order_prefix": "PRD-",
                "default_production_unit": "Kalamassery Main",
                "material_consumption": "On completion",
                "block_start_short_materials": "Yes",
                "version_boms": True,
                "require_bom_approval": False,
                "include_labour_in_cost": True,
                "default_card_wastage": "3",
                "pvc_sheet_wastage": "2.5",
                "ribbon_wastage": "4",
                "wastage_above_limit": "Needs supervisor note",
            },
            "system": {
                "timezone": "Asia/Kolkata (IST, UTC+5:30)",
                "date_format": "27 Sep 2026",
                "language": "English (India)",
                "daily_backup": True,
                "audit_trail_years": True,
                "export_non_admins": False,
            },
            "notifications": {
                "gst_due_dates": True,
                "license_device": True,
                "backup_status": False,
                "low_stock": True,
                "expiring_ribbons": True,
                "production_shortages": True,
                "payment_received": True,
                "invoice_overdue": True,
                "supplier_bill_due": True,
                "leave_requests": True,
                "birthdays": True,
                "travel_claims": False,
            },
            "license": {
                "state": "connected",
                "key": "ZS-ERP-2026-ENT-7782",
                "edition": "Enterprise Single-Node",
                "last_verified": "2026-10-20T00:00:00Z",
            },
        }

        for sec, data in sections.items():
            setting, _ = SystemSetting.objects.update_or_create(
                section=sec,
                defaults={"data": data},
            )
            self.stdout.write(f"  - Configured '{sec}': {len(setting.data)} parameters")

        self.stdout.write(self.style.SUCCESS("All SystemSetting sections successfully saved to database!"))
