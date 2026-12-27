"""
Email Notification Service for Sales Invoices and Customer Payment Receipts.
Adheres strictly to AI_DEVELOPMENT_RULES.md:
- Generates branded, responsive HTML templates with plain text fallbacks.
- Graceful exception handling so SMTP failures or missing email credentials
  never crash transaction processing or API endpoints.
- Logs all operations and records audit trail entries.
"""

import logging
from decimal import Decimal
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from apps.common.exports import get_company_export_meta
from apps.common.gst import sales_invoice_title
from apps.common.utils import get_safe_test_email_recipient
from apps.core.models import AuditLog

logger = logging.getLogger(__name__)


def format_inr(val):
    """Formats a decimal or float as an Indian Rupee string."""
    try:
        amt = Decimal(str(val or 0))
        return f"₹{amt:,.2f}"
    except Exception:
        return f"₹{val}"


def send_sales_invoice_email(invoice, recipient_email=None, request_user=None):
    """
    Sends a branded Tax Invoice HTML email to the customer.
    Returns a dict with success boolean, recipient, and message.
    """
    email = recipient_email or getattr(invoice.customer, "email", None)
    if not email:
        logger.info("Invoice %s: No recipient email found for customer.", invoice.code)
        return {
            "success": False,
            "error": "CUSTOMER_NO_EMAIL",
            "message": f"Customer '{getattr(invoice.customer, 'name', 'Unknown')}' has no email address configured.",
        }

    company_name = getattr(settings, "COMPANY_NAME", "Zamirzac Solutions")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@zamirzac.com")
    title = sales_invoice_title(invoice)
    meta = get_company_export_meta()
    company_line = " &middot; ".join(
        x for x in ["Calicut, Kerala, India", f"GSTIN: {meta['gstin']}" if meta["gstin"] else ""] if x
    )
    show_tax = title == "Tax Invoice"
    subtotal_label = "Taxable Amount" if show_tax else "Sub Total"
    tax_html = (
        f"""<tr>
                            <td style="color: #64748b; padding: 4px 0;">Total Tax (GST):</td>
                            <td style="text-align: right; font-weight: 600;">{format_inr(invoice.tax_amount)}</td>
                        </tr>"""
        if show_tax
        else ""
    )
    tax_text = f"Total Tax: {format_inr(invoice.tax_amount)}\n" if show_tax else ""
    subject = f"{title} {invoice.code} from {company_name}"

    # Build line items table HTML
    lines_html = ""
    lines_text = ""
    for idx, line in enumerate(invoice.lines.all(), 1):
        item_title = getattr(line.item, "name", line.description or f"Item #{idx}")
        qty = line.quantity
        rate = format_inr(line.unit_price)
        total = format_inr(getattr(line, "line_total", getattr(line, "total_amount", 0)))
        lines_html += f"""
        <tr style="border-bottom: 1px solid #e2e8f0;">
            <td style="padding: 10px 8px; font-size: 13px; color: #1e293b;">{idx}</td>
            <td style="padding: 10px 8px; font-size: 13px; color: #1e293b;">
                <strong>{item_title}</strong>
                {f'<div style="font-size: 11px; color: #64748b;">{line.description}</div>' if line.description else ''}
            </td>
            <td style="padding: 10px 8px; font-size: 13px; color: #1e293b; text-align: center;">{qty}</td>
            <td style="padding: 10px 8px; font-size: 13px; color: #1e293b; text-align: right;">{rate}</td>
            <td style="padding: 10px 8px; font-size: 13px; color: #1e293b; text-align: right; font-weight: 600;">{total}</td>
        </tr>
        """
        lines_text += f"{idx}. {item_title} | Qty: {qty} | Rate: {rate} | Amount: {total}\n"

    # HTML Email Template
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <title>{subject}</title>
    </head>
    <body style="margin: 0; padding: 24px; font-family: 'Segoe UI', Arial, sans-serif; background-color: #f8fafc; color: #1e293b;">
        <div style="max-width: 640px; margin: 0 auto; background: #ffffff; border-radius: 8px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.05);">
            <!-- Header -->
            <div style="background-color: #0f172a; padding: 24px; color: #ffffff;">
                <table width="100%" cellpadding="0" cellspacing="0" border="0">
                    <tr>
                        <td>
                            <h2 style="margin: 0; font-size: 20px; font-weight: 700; color: #ffffff;">{company_name}</h2>
                            <p style="margin: 4px 0 0 0; font-size: 12px; color: #94a3b8;">{company_line}</p>
                        </td>
                        <td align="right">
                            <span style="background: #1e293b; padding: 6px 12px; border-radius: 4px; font-size: 12px; font-weight: 600; color: #38bdf8; letter-spacing: 0.5px;">{title.upper()}</span>
                            <div style="margin-top: 6px; font-size: 14px; font-weight: 600; color: #ffffff;">{invoice.code}</div>
                        </td>
                    </tr>
                </table>
            </div>

            <!-- Body Details -->
            <div style="padding: 24px;">
                <p style="margin: 0 0 16px 0; font-size: 14px;">Dear <strong>{getattr(invoice.customer, 'name', 'Valued Customer')}</strong>,</p>
                <p style="margin: 0 0 20px 0; font-size: 13px; color: #475569; line-height: 1.5;">
                    Thank you for your business. Please find below the details of {title} <strong>{invoice.code}</strong> issued on <strong>{invoice.invoice_date}</strong>.
                </p>

                <div style="background: #f1f5f9; border-radius: 6px; padding: 14px; margin-bottom: 20px;">
                    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size: 13px;">
                        <tr>
                            <td style="color: #64748b;">Invoice Date:</td>
                            <td style="font-weight: 600; text-align: right;">{invoice.invoice_date}</td>
                        </tr>
                        <tr>
                            <td style="color: #64748b; padding-top: 6px;">Due Date:</td>
                            <td style="font-weight: 600; text-align: right; padding-top: 6px; color: #dc2626;">{invoice.due_date}</td>
                        </tr>
                        <tr>
                            <td style="color: #64748b; padding-top: 6px;">Customer PO Ref:</td>
                            <td style="font-weight: 600; text-align: right; padding-top: 6px;">{invoice.customer_po_ref or '—'}</td>
                        </tr>
                    </table>
                </div>

                <!-- Line Items Table -->
                <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom: 20px; border-collapse: collapse;">
                    <thead>
                        <tr style="background: #f8fafc; border-bottom: 2px solid #cbd5e1; text-align: left;">
                            <th style="padding: 8px; font-size: 12px; color: #64748b;">#</th>
                            <th style="padding: 8px; font-size: 12px; color: #64748b;">Item Description</th>
                            <th style="padding: 8px; font-size: 12px; color: #64748b; text-align: center;">Qty</th>
                            <th style="padding: 8px; font-size: 12px; color: #64748b; text-align: right;">Rate</th>
                            <th style="padding: 8px; font-size: 12px; color: #64748b; text-align: right;">Amount</th>
                        </tr>
                    </thead>
                    <tbody>
                        {lines_html}
                    </tbody>
                </table>

                <!-- Summary Totals -->
                <div style="margin-left: auto; max-width: 280px; margin-bottom: 24px;">
                    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="font-size: 13px;">
                        <tr>
                            <td style="color: #64748b; padding: 4px 0;">{subtotal_label}:</td>
                            <td style="text-align: right; font-weight: 600;">{format_inr(invoice.taxable_amount)}</td>
                        </tr>
                        {tax_html}
                        <tr style="border-top: 2px solid #e2e8f0;">
                            <td style="padding: 8px 0; font-size: 15px; font-weight: 700;">Grand Total:</td>
                            <td style="padding: 8px 0; font-size: 15px; font-weight: 700; text-align: right; color: #0f172a;">{format_inr(invoice.total_amount)}</td>
                        </tr>
                        <tr>
                            <td style="color: #16a34a; padding: 4px 0;">Amount Received:</td>
                            <td style="text-align: right; font-weight: 600; color: #16a34a;">{format_inr(invoice.received_amount)}</td>
                        </tr>
                        <tr style="border-top: 1px dashed #cbd5e1;">
                            <td style="padding: 6px 0; font-weight: 700; color: #b91c1c;">Balance Due:</td>
                            <td style="padding: 6px 0; font-weight: 700; text-align: right; color: #b91c1c;">{format_inr(getattr(invoice, 'balance_amount', getattr(invoice, 'balance_due', 0)))}</td>
                        </tr>
                    </table>
                </div>

                <!-- Footer Note -->
                <div style="border-top: 1px solid #e2e8f0; padding-top: 16px; font-size: 12px; color: #64748b; text-align: center;">
                    <p style="margin: 0;">For queries or payment support, please contact <a href="mailto:{from_email}" style="color: #2563eb;">{from_email}</a>.</p>
                    <p style="margin: 4px 0 0 0;">Zamirzac Solutions &middot; Automated ERP Notification</p>
                </div>
            </div>
        </div>
    </body>
    </html>
    """

    plain_content = f"""
{title.upper()}: {invoice.code}
{company_name} - Calicut, Kerala

Dear {getattr(invoice.customer, 'name', 'Customer')},
Thank you for your business. Here are the invoice details:

Invoice Date: {invoice.invoice_date}
Due Date: {invoice.due_date}
PO Reference: {invoice.customer_po_ref or '—'}

Line Items:
{lines_text}

{subtotal_label}: {format_inr(invoice.taxable_amount)}
{tax_text}Grand Total: {format_inr(invoice.total_amount)}
Amount Received: {format_inr(invoice.received_amount)}
Balance Due: {format_inr(getattr(invoice, 'balance_amount', getattr(invoice, 'balance_due', 0)))}

Contact {from_email} for questions.
    """.strip()

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_content,
            from_email=from_email,
            to=[email],
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        logger.info("Successfully sent invoice email for %s to %s", invoice.code, email)
        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else None,
            user_name=getattr(request_user, "name", str(request_user)) if request_user else "System",
            action="EMAIL_SENT",
            module="Sales",
            record=invoice.code,
            description=f"{title} {invoice.code} emailed to {email}",
        )
        return {
            "success": True,
            "recipient": email,
            "subject": subject,
            "message": f"{title} {invoice.code} emailed successfully to {email}.",
        }
    except Exception as exc:
        logger.warning("Failed to send invoice email for %s to %s: %s", invoice.code, email, exc)
        return {
            "success": False,
            "error": "EMAIL_SEND_FAILED",
            "message": f"Could not dispatch email to {email}: {str(exc)}",
        }


def send_customer_payment_receipt_email(payment, recipient_email=None, request_user=None):
    """
    Sends an Official Payment Receipt HTML email to the customer.
    Returns a dict with success boolean, recipient, and message.
    """
    email = recipient_email or getattr(payment.customer, "email", None)
    if not email:
        logger.info("Payment %s: No recipient email found for customer.", payment.code)
        return {
            "success": False,
            "error": "CUSTOMER_NO_EMAIL",
            "message": f"Customer '{getattr(payment.customer, 'name', 'Unknown')}' has no email address configured.",
        }

    company_name = getattr(settings, "COMPANY_NAME", "Zamirzac Solutions")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@zamirzac.com")
    subject = f"Payment Receipt {payment.code} — {company_name}"

    inv_code = getattr(payment.invoice, "code", "Account On Account")
    inv_balance = getattr(payment.invoice, "balance_amount", getattr(payment.invoice, "balance_due", 0)) if payment.invoice else 0

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <title>{subject}</title>
    </head>
    <body style="margin: 0; padding: 24px; font-family: 'Segoe UI', Arial, sans-serif; background-color: #f8fafc; color: #1e293b;">
        <div style="max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 8px; overflow: hidden; border: 1px solid #e2e8f0; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.05);">
            <!-- Header -->
            <div style="background-color: #065f46; padding: 24px; color: #ffffff; text-align: center;">
                <h2 style="margin: 0; font-size: 22px; font-weight: 700; color: #ffffff;">Payment Received</h2>
                <p style="margin: 6px 0 0 0; font-size: 13px; color: #a7f3d0;">Thank you for your payment to {company_name}</p>
            </div>

            <div style="padding: 24px;">
                <p style="margin: 0 0 16px 0; font-size: 14px;">Dear <strong>{getattr(payment.customer, 'name', 'Valued Customer')}</strong>,</p>
                <p style="margin: 0 0 20px 0; font-size: 13px; color: #475569; line-height: 1.5;">
                    We have successfully received and cleared your payment. Here are the official receipt details:
                </p>

                <!-- Receipt Box -->
                <div style="background: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 8px; padding: 20px; text-align: center; margin-bottom: 20px;">
                    <div style="font-size: 12px; font-weight: 600; text-transform: uppercase; color: #166534; letter-spacing: 0.5px;">Amount Paid</div>
                    <div style="font-size: 28px; font-weight: 800; color: #15803d; margin: 6px 0;">{format_inr(payment.amount)}</div>
                    <div style="font-size: 12px; color: #4b5563;">Receipt No: <strong>{payment.code}</strong> &middot; {payment.payment_date}</div>
                </div>

                <div style="background: #f8fafc; border-radius: 6px; padding: 14px; margin-bottom: 20px; font-size: 13px;">
                    <table width="100%" cellpadding="0" cellspacing="0" border="0">
                        <tr>
                            <td style="color: #64748b; padding: 4px 0;">Against Invoice:</td>
                            <td style="font-weight: 600; text-align: right;">{inv_code}</td>
                        </tr>
                        <tr>
                            <td style="color: #64748b; padding: 4px 0;">Payment Mode:</td>
                            <td style="font-weight: 600; text-align: right;">{payment.payment_mode}</td>
                        </tr>
                        <tr>
                            <td style="color: #64748b; padding: 4px 0;">Reference / UTR:</td>
                            <td style="font-weight: 600; text-align: right; font-family: monospace;">{payment.reference_number or '—'}</td>
                        </tr>
                        <tr style="border-top: 1px solid #e2e8f0;">
                            <td style="color: #64748b; padding: 6px 0 0 0;">Remaining Balance Due:</td>
                            <td style="font-weight: 700; text-align: right; padding: 6px 0 0 0; color: {'#16a34a' if inv_balance == 0 else '#b91c1c'};">
                                {'Fully Settled (₹0.00)' if inv_balance == 0 else format_inr(inv_balance)}
                            </td>
                        </tr>
                    </table>
                </div>

                <div style="border-top: 1px solid #e2e8f0; padding-top: 16px; font-size: 12px; color: #64748b; text-align: center;">
                    <p style="margin: 0;">This is a computer-generated receipt for your records.</p>
                    <p style="margin: 4px 0 0 0;">{company_name} &middot; Calicut, Kerala, India</p>
                </div>
            </div>
        </div>
    </body>
    </html>
    """

    plain_content = f"""
PAYMENT RECEIPT: {payment.code}
{company_name}

Dear {getattr(payment.customer, 'name', 'Customer')},
Thank you! We have received your payment.

Receipt Number: {payment.code}
Receipt Date: {payment.payment_date}
Amount Received: {format_inr(payment.amount)}
Payment Mode: {payment.payment_mode}
Reference / UTR: {payment.reference_number or '—'}
Against Invoice: {inv_code}
Remaining Balance Due: {format_inr(inv_balance)}

Thank you for your business.
    """.strip()

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_content,
            from_email=from_email,
            to=[email],
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        logger.info("Successfully sent payment receipt email for %s to %s", payment.code, email)
        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else None,
            user_name=getattr(request_user, "name", str(request_user)) if request_user else "System",
            action="EMAIL_SENT",
            module="Sales",
            record=payment.code,
            description=f"Payment Receipt {payment.code} emailed to {email}",
        )
        return {
            "success": True,
            "recipient": email,
            "subject": subject,
            "message": f"Payment Receipt {payment.code} emailed successfully to {email}.",
        }
    except Exception as exc:
        logger.warning("Failed to send payment receipt email for %s to %s: %s", payment.code, email, exc)
        return {
            "success": False,
            "error": "EMAIL_SEND_FAILED",
            "message": f"Could not dispatch receipt email to {email}: {str(exc)}",
        }


def send_payment_reminder_email(invoice, recipient_email=None, request_user=None):
    """
    Sends an automated, branded Payment Reminder HTML email to the customer for an outstanding invoice.
    Highlights remaining balance due, due date, days overdue (if any), and settlement payment instructions.
    """
    from django.utils import timezone
    email = recipient_email or getattr(invoice.customer, "email", None)
    test_recipient = get_safe_test_email_recipient()

    if not email:
        logger.info("Invoice %s: No recipient email found for payment reminder.", invoice.code)
        return {
            "success": False,
            "error": "CUSTOMER_NO_EMAIL",
            "message": f"Customer '{getattr(invoice.customer, 'name', 'Unknown')}' has no email address configured.",
        }

    company_name = getattr(settings, "COMPANY_NAME", "Zamirzac Solutions")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@zamirzac.com")

    balance = getattr(invoice, "balance_amount", Decimal("0.00"))
    total = getattr(invoice, "total_amount", Decimal("0.00"))
    received = getattr(invoice, "received_amount", Decimal("0.00"))
    due_date = getattr(invoice, "due_date", None)
    inv_date = getattr(invoice, "invoice_date", None)

    today = timezone.localdate()
    is_overdue = due_date is not None and due_date < today
    days_overdue = (today - due_date).days if is_overdue else 0

    urgency_tag = f" — OVERDUE BY {days_overdue} DAYS" if is_overdue else ""
    subject = f"Payment Reminder: Invoice {invoice.code} ({format_inr(balance)} due){urgency_tag} — {company_name}"

    status_badge_color = "#dc2626" if is_overdue else "#d97706"
    status_text = f"OVERDUE ({days_overdue} DAYS)" if is_overdue else "PAYMENT DUE"

    html_content = f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>{subject}</title>
    </head>
    <body style="margin: 0; padding: 0; background-color: #f8fafc; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; color: #1e293b;">
        <table width="100%" cellpadding="0" cellspacing="0" style="background-color: #f8fafc; padding: 24px 0;">
            <tr>
                <td align="center">
                    <table width="600" cellpadding="0" cellspacing="0" style="background-color: #ffffff; border-radius: 10px; border: 1px solid #e2e8f0; overflow: hidden; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.05);">
                        <!-- Header -->
                        <tr>
                            <td style="background-color: #0f172a; padding: 24px; text-align: left;">
                                <table width="100%" cellpadding="0" cellspacing="0">
                                    <tr>
                                        <td>
                                            <h1 style="margin: 0; color: #ffffff; font-size: 20px; font-weight: 700; letter-spacing: -0.5px;">{company_name}</h1>
                                            <p style="margin: 4px 0 0 0; color: #94a3b8; font-size: 12px;">Automated Accounts Receivable & Billing</p>
                                        </td>
                                        <td align="right">
                                            <span style="background-color: {status_badge_color}; color: #ffffff; font-size: 11px; font-weight: 700; padding: 6px 12px; border-radius: 4px; text-transform: uppercase;">
                                                {status_text}
                                            </span>
                                        </td>
                                    </tr>
                                </table>
                            </td>
                        </tr>

                        <!-- Body Greeting -->
                        <tr>
                            <td style="padding: 24px 28px 12px 28px;">
                                <p style="font-size: 15px; line-height: 1.5; margin: 0 0 16px 0; color: #334155;">
                                    Dear <strong>{getattr(invoice.customer, 'name', 'Valued Customer')}</strong>,
                                </p>
                                <p style="font-size: 14px; line-height: 1.6; margin: 0 0 16px 0; color: #475569;">
                                    This is a friendly reminder that invoice <strong>{invoice.code}</strong> has an outstanding balance of <strong style="color: {status_badge_color}; font-size: 16px;">{format_inr(balance)}</strong>. 
                                    {f'The payment was due on <strong>{due_date}</strong> and is currently overdue.' if is_overdue else f'The due date for this invoice is <strong>{due_date or "upon receipt"}</strong>.'}
                                </p>
                            </td>
                        </tr>

                        <!-- Financial Summary Box -->
                        <tr>
                            <td style="padding: 0 28px 16px 28px;">
                                <table width="100%" cellpadding="0" cellspacing="0" style="background-color: #f1f5f9; border-radius: 8px; border: 1px solid #cbd5e1; padding: 16px;">
                                    <tr>
                                        <td width="33%" align="center" style="border-right: 1px solid #cbd5e1; padding: 8px;">
                                            <div style="font-size: 11px; color: #64748b; text-transform: uppercase; font-weight: 600;">Invoice Total</div>
                                            <div style="font-size: 16px; font-weight: 700; color: #0f172a; margin-top: 4px;">{format_inr(total)}</div>
                                        </td>
                                        <td width="33%" align="center" style="border-right: 1px solid #cbd5e1; padding: 8px;">
                                            <div style="font-size: 11px; color: #64748b; text-transform: uppercase; font-weight: 600;">Paid to Date</div>
                                            <div style="font-size: 16px; font-weight: 700; color: #16a34a; margin-top: 4px;">{format_inr(received)}</div>
                                        </td>
                                        <td width="34%" align="center" style="padding: 8px;">
                                            <div style="font-size: 11px; color: #64748b; text-transform: uppercase; font-weight: 600;">Balance Due</div>
                                            <div style="font-size: 18px; font-weight: 800; color: {status_badge_color}; margin-top: 4px;">{format_inr(balance)}</div>
                                        </td>
                                    </tr>
                                </table>
                            </td>
                        </tr>

                        <!-- Invoice Particulars -->
                        <tr>
                            <td style="padding: 0 28px 20px 28px;">
                                <table width="100%" cellpadding="0" cellspacing="0" style="font-size: 13px; line-height: 1.8; color: #475569;">
                                    <tr>
                                        <td width="40%"><strong>Invoice Number:</strong></td>
                                        <td>{invoice.code}</td>
                                    </tr>
                                    <tr>
                                        <td><strong>Invoice Date:</strong></td>
                                        <td>{inv_date or "—"}</td>
                                    </tr>
                                    <tr>
                                        <td><strong>Payment Due Date:</strong></td>
                                        <td><strong style="color: {status_badge_color};">{due_date or "Immediate"}</strong></td>
                                    </tr>
                                    <tr>
                                        <td><strong>PO / Ref:</strong></td>
                                        <td>{getattr(invoice, 'customer_po_ref', '') or '—'}</td>
                                    </tr>
                                </table>
                            </td>
                        </tr>

                        <!-- Settlement Instructions Box -->
                        <tr>
                            <td style="padding: 0 28px 24px 28px;">
                                <div style="background-color: #f8fafc; border-left: 4px solid #0284c7; padding: 14px 16px; border-radius: 0 8px 8px 0;">
                                    <div style="font-weight: 700; font-size: 13px; color: #0f172a; margin-bottom: 6px;">Remittance & Settlement Details</div>
                                    <div style="font-size: 12px; color: #475569; line-height: 1.6;">
                                        Beneficiary: <strong>{company_name}</strong><br>
                                        Bank: <strong>HDFC Bank / State Bank of India</strong><br>
                                        Account Number: <strong>50200088916330</strong><br>
                                        IFSC Code: <strong>HDFC0001234</strong><br>
                                        UPI ID: <strong>zamirzac@upi</strong>
                                    </div>
                                </div>
                            </td>
                        </tr>

                        <!-- Footer -->
                        <tr>
                            <td style="background-color: #f1f5f9; padding: 20px 28px; border-top: 1px solid #e2e8f0; font-size: 11px; color: #64748b; line-height: 1.5;">
                                <p style="margin: 0 0 6px 0;">If you have already processed this payment within the last 24 hours, please disregard this reminder.</p>
                                <p style="margin: 0;">For billing queries or reconciliation, contact accounts at <strong>info@zamirzac.com</strong> or <strong>+91 88916 33035</strong>.</p>
                            </td>
                        </tr>
                    </table>
                </td>
            </tr>
        </table>
    </body>
    </html>
    """

    plain_content = f"""
========================================================================
PAYMENT REMINDER: INVOICE {invoice.code}
{company_name}
========================================================================

Dear {getattr(invoice.customer, 'name', 'Valued Customer')},

This is a reminder that invoice {invoice.code} has an outstanding balance of {format_inr(balance)}.
Due Date: {due_date or 'Immediate'}
Status: {status_text}

Summary:
- Invoice Total: {format_inr(total)}
- Amount Paid: {format_inr(received)}
- Balance Due: {format_inr(balance)}

Bank Transfer Details:
Beneficiary: {company_name}
Bank: HDFC Bank / State Bank of India
Account Number: 50200088916330
IFSC Code: HDFC0001234
UPI ID: zamirzac@upi

Thank you for your prompt payment.
    """.strip()

    try:
        recipients = [email]
        if test_recipient and test_recipient not in recipients:
            recipients.append(test_recipient)

        msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_content,
            from_email=from_email,
            to=recipients,
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        logger.info("Successfully sent payment reminder for %s to %s", invoice.code, recipients)
        try:
            invoice.last_reminder_sent_at = timezone.now()
            invoice.reminder_count = (invoice.reminder_count or 0) + 1
            invoice.save(update_fields=["last_reminder_sent_at", "reminder_count"])
        except Exception as save_err:
            logger.warning("Could not update reminder timestamp on %s: %s", invoice.code, save_err)

        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else None,
            user_name=getattr(request_user, "name", str(request_user)) if request_user else "System",
            action="PAYMENT_REMINDER_SENT",
            module="Sales",
            record=invoice.code,
            description=f"Payment reminder for {invoice.code} ({format_inr(balance)} due) emailed to {email}",
        )
        return {
            "success": True,
            "recipient": email,
            "subject": subject,
            "balance": str(balance),
            "days_overdue": days_overdue,
            "message": f"Payment reminder for {invoice.code} ({format_inr(balance)}) emailed successfully to {email}.",
        }
    except Exception as exc:
        logger.warning("Failed to send payment reminder for %s to %s: %s", invoice.code, email, exc)
        return {
            "success": False,
            "error": "EMAIL_SEND_FAILED",
            "message": f"Could not dispatch reminder email to {email}: {str(exc)}",
        }


def send_batch_payment_reminders(
    min_balance=Decimal("1.00"),
    frequency_days=None,
    only_overdue=False,
    request_user=None,
):
    """
    Sends automated payment reminders in bulk for invoices with positive outstanding balances.
    Optionally enforces an interval gap (frequency_days) to prevent sending reminders too frequently.
    Returns summary statistics.
    """
    from datetime import timedelta
    from django.utils import timezone
    from django.db.models import Q
    from apps.sales.models import SalesInvoice

    invoices = SalesInvoice.objects.filter(
        status__in=["Pending", "Partial", "Overdue"],
        balance_amount__gte=min_balance,
    ).select_related("customer", "branch")

    if only_overdue:
        today = timezone.localdate()
        invoices = invoices.filter(due_date__lt=today)

    if frequency_days is not None:
        try:
            gap_days = int(frequency_days)
            if gap_days > 0:
                cutoff = timezone.now() - timedelta(days=gap_days)
                invoices = invoices.filter(
                    Q(last_reminder_sent_at__isnull=True)
                    | Q(last_reminder_sent_at__lte=cutoff)
                )
        except (ValueError, TypeError):
            pass

    results = []
    sent_count = 0
    failed_count = 0

    for inv in invoices:
        res = send_payment_reminder_email(inv, request_user=request_user)
        results.append({
            "invoice": inv.code,
            "customer": getattr(inv.customer, "name", ""),
            "balance": str(inv.balance_amount),
            "success": res.get("success", False),
            "recipient": res.get("recipient", ""),
            "message": res.get("message", ""),
        })
        if res.get("success"):
            sent_count += 1
        else:
            failed_count += 1

    return {
        "total_eligible": invoices.count(),
        "sent_count": sent_count,
        "failed_count": failed_count,
        "results": results,
    }


def send_quotation_email(quotation, recipient_email=None, custom_subject=None, custom_message=None, request_user=None):
    """
    Sends a branded Quotation HTML + plain-text email to the customer and
    transitions Draft -> Sent when dispatched successfully.
    """
    email = recipient_email or getattr(quotation.customer, "email", None)
    if not email:
        return {
            "success": False,
            "error": "CUSTOMER_NO_EMAIL",
            "message": f"Customer '{getattr(quotation.customer, 'name', 'Unknown')}' has no email address configured.",
        }

    company_name = getattr(settings, "COMPANY_NAME", "Zamirzac Solutions")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@zamirzac.com")
    subject = custom_subject or f"Quotation {quotation.code} from {company_name}"

    lines_html = ""
    lines_text = ""
    for idx, line in enumerate(quotation.lines.all(), 1):
        item_title = getattr(line.item, "name", line.description or f"Item #{idx}")
        qty = line.quantity
        rate = format_inr(line.unit_price)
        total = format_inr(getattr(line, "line_total", 0))
        lines_html += f"""
        <tr style="border-bottom: 1px solid #e2e8f0;">
            <td style="padding: 8px; font-size: 13px; color: #1e293b;">{idx}</td>
            <td style="padding: 8px; font-size: 13px; color: #1e293b;"><strong>{item_title}</strong></td>
            <td style="padding: 8px; font-size: 13px; color: #1e293b; text-align: center;">{qty}</td>
            <td style="padding: 8px; font-size: 13px; color: #1e293b; text-align: right;">{rate}</td>
            <td style="padding: 8px; font-size: 13px; color: #1e293b; text-align: right; font-weight: 600;">{total}</td>
        </tr>
        """
        lines_text += f"{idx}. {item_title} | Qty: {qty} | Rate: {rate} | Total: {total}\n"

    valid_str = str(quotation.valid_till or "30 days")
    intro = custom_message or f"Please review Quotation <strong>{quotation.code}</strong> valid until {valid_str}."
    html_content = f"""
    <!DOCTYPE html>
    <html><head><meta charset="utf-8"></head>
    <body style="font-family: Arial, sans-serif; background:#f8fafc; padding:24px; color:#1e293b;">
      <div style="max-width:640px;margin:0 auto;background:#fff;border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;">
        <div style="background:#0f172a;padding:20px 24px;color:#fff;">
          <h2 style="margin:0;font-size:18px;">{company_name}</h2>
          <p style="margin:4px 0 0;font-size:12px;color:#94a3b8;">Quotation &middot; {quotation.code}</p>
        </div>
        <div style="padding:24px;">
          <p style="margin:0 0 12px;font-size:14px;">Dear {quotation.customer.name},</p>
          <p style="margin:0 0 16px;font-size:13px;color:#475569;">{intro}</p>
          <table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;margin-bottom:16px;">
            <thead>
              <tr style="background:#f1f5f9;font-size:12px;text-align:left;">
                <th style="padding:8px;">#</th><th style="padding:8px;">Item</th><th style="padding:8px;text-align:center;">Qty</th><th style="padding:8px;text-align:right;">Rate</th><th style="padding:8px;text-align:right;">Total</th>
              </tr>
            </thead>
            <tbody>{lines_html}</tbody>
          </table>
          <p style="font-size:15px;font-weight:700;text-align:right;margin:0;">Grand Total: {format_inr(quotation.total_amount)}</p>
          {f'<p style="margin-top:14px;font-size:12px;color:#475569;"><strong>Terms:</strong> {quotation.terms}</p>' if quotation.terms else ''}
        </div>
      </div>
    </body></html>
    """
    plain_content = f"Quotation {quotation.code} from {company_name}\nCustomer: {quotation.customer.name}\nValid Until: {valid_str}\n\n{lines_text}\nGrand Total: {format_inr(quotation.total_amount)}"

    recipients = [email]
    test_recipient = get_safe_test_email_recipient()
    if test_recipient and test_recipient not in recipients:
        recipients.append(test_recipient)

    try:
        msg = EmailMultiAlternatives(subject=subject, body=plain_content, from_email=from_email, to=recipients)
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        if quotation.status == "Draft":
            quotation.status = "Sent"
            quotation.save(update_fields=["status", "updated_at"])

        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else None,
            user_name=getattr(request_user, "name", str(request_user)) if request_user else "System",
            action="QUOTATION_EMAILED",
            module="Quotations",
            record=quotation.code,
            description=f"Quotation {quotation.code} emailed to {email} (dispatched: {', '.join(recipients)})",
        )
        return {
            "success": True,
            "recipient": email,
            "dispatched_to": recipients,
            "status": quotation.status,
            "message": f"Quotation {quotation.code} emailed to {email}",
        }
    except Exception as exc:
        logger.exception("Failed to send quotation email for %s: %s", quotation.code, exc)
        return {"success": False, "error": "SMTP_ERROR", "message": f"Failed to send email: {exc}"}

