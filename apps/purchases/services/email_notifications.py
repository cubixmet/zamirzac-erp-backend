"""
Email Notification Service for Purchase Orders and Supplier Bill Remittance Advices.
Conforms strictly to AI_DEVELOPMENT_RULES.md:
- Generates branded, responsive HTML templates with plain text fallbacks.
- Graceful exception handling so SMTP failures or missing email credentials
  never crash transaction processing or API endpoints.
- Logs all operations and records audit trail entries.
- Includes TEST_EMAIL_RECIPIENT only when ENVIRONMENT is explicitly 'development'.
"""

import logging
from decimal import Decimal
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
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


def send_purchase_order_email(
    order,
    recipient_email=None,
    request_user=None,
    *,
    custom_subject: str | None = None,
    custom_body: str | None = None,
):
    """
    Sends a branded Purchase Order HTML email to the vendor/supplier.
    When order.order_mode == 'RFQ', sends a clean no-price item & quantity requirement list.
    """
    email = recipient_email or getattr(order.supplier, "email", None)
    if not email:
        logger.info("PO %s: No recipient email found for supplier.", order.code)
        return {
            "success": False,
            "error": "SUPPLIER_NO_EMAIL",
            "message": f"Supplier '{getattr(order.supplier, 'name', 'Unknown')}' has no email address configured.",
        }

    is_rfq = getattr(order, "order_mode", "Priced") == "RFQ"
    company_name = getattr(settings, "COMPANY_NAME", "Zamirzac Solutions")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@zamirzac.com")
    default_subj = (
        f"Material Order List / RFQ {order.code} from {company_name}"
        if is_rfq
        else f"Purchase Order {order.code} from {company_name}"
    )
    subject = (custom_subject or "").strip() or default_subj

    lines_html = ""
    lines_text = ""
    for idx, line in enumerate(order.lines.select_related("item__uom").all(), 1):
        item_title = getattr(line.item, "name", getattr(line, "notes", None) or f"Item #{idx}")
        uom_code = getattr(getattr(line.item, "uom", None), "code", "") or "Nos"
        qty = line.quantity
        if is_rfq:
            lines_html += f"""
            <tr style="border-bottom: 1px solid #e2e8f0;">
                <td style="padding: 10px 8px; font-size: 13px; color: #1e293b;">{idx}</td>
                <td style="padding: 10px 8px; font-size: 13px; color: #1e293b;">
                    <strong>{item_title}</strong>
                    {f'<div style="font-size: 11px; color: #64748b;">{line.notes}</div>' if getattr(line, "notes", None) else ''}
                </td>
                <td style="padding: 10px 8px; font-size: 13px; color: #1e293b; text-align: right;">{qty} {uom_code}</td>
            </tr>
            """
            lines_text += f"{idx}. {item_title} — Qty: {qty} {uom_code}\n"
        else:
            rate = format_inr(line.unit_price)
            total = format_inr(getattr(line, "line_total", 0))
            lines_html += f"""
            <tr style="border-bottom: 1px solid #e2e8f0;">
                <td style="padding: 10px 8px; font-size: 13px; color: #1e293b;">{idx}</td>
                <td style="padding: 10px 8px; font-size: 13px; color: #1e293b;">
                    <strong>{item_title}</strong>
                    {f'<div style="font-size: 11px; color: #64748b;">{line.notes}</div>' if getattr(line, "notes", None) else ''}
                </td>
                <td style="padding: 10px 8px; font-size: 13px; color: #1e293b; text-align: right;">{qty} {uom_code}</td>
                <td style="padding: 10px 8px; font-size: 13px; color: #1e293b; text-align: right;">{rate}</td>
                <td style="padding: 10px 8px; font-size: 13px; color: #1e293b; text-align: right;">{line.tax_rate}%</td>
                <td style="padding: 10px 8px; font-size: 13px; color: #1e293b; text-align: right; font-weight: 600;">{total}</td>
            </tr>
            """
            lines_text += f"{idx}. {item_title} | Qty: {qty} {uom_code} | Rate: {rate} | GST: {line.tax_rate}% | Total: {total}\n"

    branch_name = getattr(order.branch, "name", "Main Warehouse")
    expected_date = str(order.expected_delivery_date or "As agreed")
    table_headers = (
        '<th style="width: 30px;">#</th><th>Item Description</th><th class="right">Qty Required</th>'
        if is_rfq
        else '<th style="width: 30px;">#</th><th>Item Description</th><th class="right">Qty</th><th class="right">Rate</th><th class="right">GST</th><th class="right">Total</th>'
    )
    totals_block = (
        ""
        if is_rfq
        else f"""
                <div class="totals">
                    <div class="totals-row">
                        <div class="totals-label">Taxable Amount:</div>
                        <div class="totals-val">{format_inr(order.taxable_amount)}</div>
                    </div>
                    {f'<div class="totals-row"><div class="totals-label">CGST:</div><div class="totals-val">{format_inr(order.cgst_amount)}</div></div>' if order.cgst_amount else ''}
                    {f'<div class="totals-row"><div class="totals-label">SGST:</div><div class="totals-val">{format_inr(order.sgst_amount)}</div></div>' if order.sgst_amount else ''}
                    {f'<div class="totals-row"><div class="totals-label">IGST:</div><div class="totals-val">{format_inr(order.igst_amount)}</div></div>' if order.igst_amount else ''}
                    <div class="totals-row grand-total">
                        <div class="totals-label">Total Order Value:</div>
                        <div class="totals-val">{format_inr(order.total_amount)}</div>
                    </div>
                </div>"""
    )
    intro_html = (
        f'<div style="margin-bottom: 14px; font-size: 13px; color: #1e293b; white-space: pre-line;">{custom_body}</div>'
        if (custom_body or "").strip()
        else ""
    )

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <style>
            body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 20px; }}
            .container {{ max-width: 650px; margin: 0 auto; background: #ffffff; border-radius: 8px; border: 1px solid #e2e8f0; overflow: hidden; }}
            .header {{ background-color: #0f172a; color: #ffffff; padding: 24px; }}
            .header h1 {{ margin: 0 0 4px 0; font-size: 20px; font-weight: 600; }}
            .header p {{ margin: 0; font-size: 13px; color: #94a3b8; }}
            .content {{ padding: 24px; }}
            .meta-grid {{ display: table; width: 100%; margin-bottom: 24px; }}
            .meta-col {{ display: table-cell; width: 50%; vertical-align: top; font-size: 13px; line-height: 1.5; color: #334155; }}
            .meta-col strong {{ color: #0f172a; }}
            .table {{ width: 100%; border-collapse: collapse; margin-top: 16px; }}
            .table th {{ background: #f1f5f9; padding: 10px 8px; font-size: 12px; font-weight: 600; text-align: left; color: #475569; border-bottom: 2px solid #cbd5e1; }}
            .table th.right {{ text-align: right; }}
            .totals {{ margin-top: 20px; border-top: 2px solid #e2e8f0; padding-top: 12px; }}
            .totals-row {{ display: table; width: 100%; font-size: 13px; margin-bottom: 6px; color: #475569; }}
            .totals-label {{ display: table-cell; text-align: right; width: 80%; padding-right: 12px; }}
            .totals-val {{ display: table-cell; text-align: right; width: 20%; font-weight: 600; color: #0f172a; }}
            .grand-total {{ font-size: 16px; color: #0f172a; font-weight: 700; margin-top: 8px; border-top: 1px dashed #cbd5e1; padding-top: 8px; }}
            .footer {{ background: #f8fafc; border-top: 1px solid #e2e8f0; padding: 16px 24px; font-size: 12px; color: #64748b; text-align: center; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <h1>{company_name}</h1>
                <p>{'Purchase Requirement List / Order' if is_rfq else 'Purchase Order'} · {order.code}</p>
            </div>
            <div class="content">
                {intro_html}
                <div class="meta-grid">
                    <div class="meta-col">
                        <strong>Vendor:</strong><br>
                        {order.supplier.name}<br>
                        {f'GSTIN: {order.supplier.gstin}<br>' if getattr(order.supplier, 'gstin', None) else ''}
                        {f'Contact: {order.supplier.contact_person}<br>' if getattr(order.supplier, 'contact_person', None) else ''}
                        {f'Email: {order.supplier.email}<br>' if getattr(order.supplier, 'email', None) else ''}
                    </div>
                    <div class="meta-col" style="text-align: right;">
                        <strong>Order Ref:</strong> {order.code}<br>
                        <strong>Order Date:</strong> {order.order_date}<br>
                        <strong>Expected Delivery:</strong> {expected_date}<br>
                        <strong>Delivery Branch:</strong> {branch_name}<br>
                        <strong>Status:</strong> {order.status}
                    </div>
                </div>

                <table class="table">
                    <thead>
                        <tr>{table_headers}</tr>
                    </thead>
                    <tbody>
                        {lines_html}
                    </tbody>
                </table>

                {totals_block}

                {f'<div style="margin-top: 20px; padding: 12px; background: #f1f5f9; border-radius: 6px; font-size: 12px; color: #334155;"><strong>Delivery / Special Notes:</strong><br>{order.notes}</div>' if order.notes else ''}
            </div>
            <div class="footer">
                Please confirm stock availability, pricing & expected dispatch schedule.<br>
                This is an official computer-generated order issued by {company_name}.
            </div>
        </div>
    </body>
    </html>
    """

    plain_content = (custom_body or "").strip() or (
        f"""
{'ORDER REQUIREMENT LIST' if is_rfq else 'PURCHASE ORDER'}: {order.code}
From: {company_name}
To: {order.supplier.name}

Order Date: {order.order_date}
Expected Delivery: {expected_date}
Delivery Branch: {branch_name}

ITEMS NEEDED:
{lines_text}
{'' if is_rfq else f'Total Order Value: {format_inr(order.total_amount)}'}
Notes: {order.notes or 'None'}

Please confirm availability & dispatch timeline.
        """.strip()
    )

    # Configure recipient list: add configured TEST_EMAIL_RECIPIENT only in explicit development
    recipients = [email]
    test_recipient = get_safe_test_email_recipient()
    if test_recipient and test_recipient not in recipients:
        recipients.append(test_recipient)

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_content,
            from_email=from_email,
            to=recipients,
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        # Update order status to Sent if currently Draft
        if order.status == "Draft":
            order.status = "Sent"
            order.save(update_fields=["status"])

        # Audit log
        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else None,
            user_name=getattr(request_user, "name", str(request_user)) if request_user else "System",
            action="PURCHASE_ORDER_SENT",
            module="Purchase",
            record=order.code,
            description=f"Purchase Order {order.code} emailed to {email} (dispatched: {', '.join(recipients)})",
        )

        return {
            "success": True,
            "recipient": email,
            "dispatched_to": recipients,
            "message": f"Purchase Order {order.code} successfully dispatched to {email}",
        }
    except Exception as e:
        logger.exception("Failed to send purchase order email for %s: %s", order.code, e)
        return {
            "success": False,
            "error": "SMTP_ERROR",
            "message": f"Failed to send email: {str(e)}",
        }


def send_bill_remittance_advice_email(bill, payment_details=None, recipient_email=None, request_user=None):
    """
    Sends a branded Payment Remittance Advice HTML email to the supplier confirming payment.
    Returns a dict with success boolean, recipient, and message.
    """
    email = recipient_email or getattr(bill.supplier, "email", None)
    if not email:
        logger.info("Bill %s: No recipient email found for supplier.", bill.code)
        return {
            "success": False,
            "error": "SUPPLIER_NO_EMAIL",
            "message": f"Supplier '{getattr(bill.supplier, 'name', 'Unknown')}' has no email address configured.",
        }

    company_name = getattr(settings, "COMPANY_NAME", "Zamirzac Solutions")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@zamirzac.com")
    subject = f"Payment Remittance Advice for {bill.code} - {company_name}"

    payment_info = payment_details or {}
    paid_now = payment_info.get("amount") or bill.paid_amount
    pay_mode = payment_info.get("mode") or "Bank Transfer (NEFT/RTGS)"
    pay_ref = payment_info.get("ref") or bill.supplier_bill_no or "Direct Settlement"
    pay_account = payment_info.get("account") or "Operating Account"

    # Fetch supplier primary bank account if exists
    bank_account = bill.supplier.bank_accounts.filter(is_primary=True).first()
    if not bank_account:
        bank_account = bill.supplier.bank_accounts.first()

    bank_html = ""
    bank_text = ""
    if bank_account:
        masked_acc = f"XXXXXX{bank_account.account_number[-4:]}" if len(bank_account.account_number) >= 4 else bank_account.account_number
        bank_html = f"""
        <div style="margin-top: 16px; padding: 12px; background: #f8fafc; border-radius: 6px; border: 1px solid #e2e8f0; font-size: 13px;">
            <strong>Remittance Destination Account:</strong><br>
            Beneficiary: {bank_account.beneficiary_name}<br>
            Bank & Branch: {bank_account.bank_name}{f' - {bank_account.branch_name}' if bank_account.branch_name else ''}<br>
            A/C Number: <span style="font-family: monospace;">{masked_acc}</span><br>
            IFSC Code: <span style="font-family: monospace;">{bank_account.ifsc_code}</span>
        </div>
        """
        bank_text = f"\nBeneficiary: {bank_account.beneficiary_name}\nBank: {bank_account.bank_name}\nA/C: {masked_acc}\nIFSC: {bank_account.ifsc_code}\n"

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <style>
            body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 20px; }}
            .container {{ max-width: 600px; margin: 0 auto; background: #ffffff; border-radius: 8px; border: 1px solid #e2e8f0; overflow: hidden; }}
            .header {{ background-color: #047857; color: #ffffff; padding: 24px; text-align: center; }}
            .header h1 {{ margin: 0 0 4px 0; font-size: 20px; font-weight: 600; }}
            .header p {{ margin: 0; font-size: 13px; color: #d1fae5; }}
            .badge {{ display: inline-block; padding: 4px 12px; background: #ecfdf5; color: #047857; border-radius: 9999px; font-size: 12px; font-weight: 600; margin-top: 8px; }}
            .content {{ padding: 24px; font-size: 14px; color: #334155; line-height: 1.5; }}
            .amount-box {{ text-align: center; margin: 20px 0; padding: 16px; background: #f0fdf4; border-radius: 8px; border: 1px solid #bbf7d0; }}
            .amount-box .val {{ font-size: 26px; font-weight: 700; color: #166534; }}
            .amount-box .lbl {{ font-size: 12px; color: #15803d; }}
            .detail-row {{ display: table; width: 100%; padding: 8px 0; border-bottom: 1px solid #f1f5f9; font-size: 13px; }}
            .detail-lbl {{ display: table-cell; color: #64748b; width: 45%; }}
            .detail-val {{ display: table-cell; font-weight: 600; color: #0f172a; text-align: right; }}
            .footer {{ background: #f8fafc; border-top: 1px solid #e2e8f0; padding: 16px 24px; font-size: 12px; color: #64748b; text-align: center; }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <h1>Payment Remittance Advice</h1>
                <p>{company_name}</p>
            </div>
            <div class="content">
                <p>Dear <strong>{bill.supplier.name}</strong>,</p>
                <p>We are pleased to inform you that a payment has been processed against your bill reference <strong>{bill.code}</strong>.</p>

                <div class="amount-box">
                    <div class="lbl">AMOUNT REMITTED</div>
                    <div class="val">{format_inr(paid_now)}</div>
                </div>

                <div class="detail-row">
                    <div class="detail-lbl">Internal Bill Reference:</div>
                    <div class="detail-val">{bill.code}</div>
                </div>
                {f'<div class="detail-row"><div class="detail-lbl">Supplier Invoice No:</div><div class="detail-val">{bill.supplier_bill_no}</div></div>' if bill.supplier_bill_no else ''}
                <div class="detail-row">
                    <div class="detail-lbl">Payment Mode:</div>
                    <div class="detail-val">{pay_mode}</div>
                </div>
                <div class="detail-row">
                    <div class="detail-lbl">Transaction Reference / UTR:</div>
                    <div class="detail-val" style="font-family: monospace;">{pay_ref}</div>
                </div>
                <div class="detail-row">
                    <div class="detail-lbl">Paid From Account:</div>
                    <div class="detail-val">{pay_account}</div>
                </div>
                <div class="detail-row">
                    <div class="detail-lbl">Total Bill Amount:</div>
                    <div class="detail-val">{format_inr(bill.total_amount)}</div>
                </div>
                <div class="detail-row">
                    <div class="detail-lbl">Remaining Balance Due:</div>
                    <div class="detail-val" style="color: {'#166534' if bill.balance_amount == 0 else '#b45309'};">{format_inr(bill.balance_amount)}</div>
                </div>

                {bank_html}
            </div>
            <div class="footer">
                Thank you for your business partnership with {company_name}.<br>
                For any reconciliation questions, please contact our accounts desk.
            </div>
        </div>
    </body>
    </html>
    """

    plain_content = f"""
PAYMENT REMITTANCE ADVICE
From: {company_name}
To: {bill.supplier.name}

We have processed a payment of {format_inr(paid_now)} against bill {bill.code}.

Bill Reference: {bill.code}
Supplier Invoice No: {bill.supplier_bill_no or 'N/A'}
Payment Mode: {pay_mode}
Transaction Reference / UTR: {pay_ref}
Paid From: {pay_account}
Total Bill Amount: {format_inr(bill.total_amount)}
Remaining Balance: {format_inr(bill.balance_amount)}
{bank_text}
Thank you for your partnership with {company_name}.
    """.strip()

    recipients = [email]
    test_recipient = get_safe_test_email_recipient()
    if test_recipient and test_recipient not in recipients:
        recipients.append(test_recipient)

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_content,
            from_email=from_email,
            to=recipients,
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send(fail_silently=False)

        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else None,
            user_name=getattr(request_user, "name", str(request_user)) if request_user else "System",
            action="REMITTANCE_ADVICE_SENT",
            module="Purchase",
            record=bill.code,
            description=f"Remittance advice for {bill.code} (₹{paid_now}) emailed to {email} (dispatched: {', '.join(recipients)})",
        )

        return {
            "success": True,
            "recipient": email,
            "dispatched_to": recipients,
            "message": f"Remittance advice for {bill.code} successfully dispatched to {email}",
        }
    except Exception as e:
        logger.exception("Failed to send remittance advice for %s: %s", bill.code, e)
        return {
            "success": False,
            "error": "SMTP_ERROR",
            "message": f"Failed to send email: {str(e)}",
        }
