"""
Automated GST Return Email Dispatch Service for Zamirzac Solutions ERP.
Generates GSTR-1, GSTR-2B (ITC), and GSTR-3B summary statements and emails them
directly to Chartered Accountants / Finance team with attached CSV reports.
Adheres strictly to AI_DEVELOPMENT_RULES.md.
"""

import io
import csv
import logging
from decimal import Decimal, ROUND_HALF_UP
from datetime import date, timedelta
from django.conf import settings
from django.utils import timezone
from django.core.mail import EmailMultiAlternatives
from apps.common.gst import gst_registered
from apps.common.utils import sanitize_csv_cell
from apps.sales.models import CreditNote, SalesInvoice, SalesReturn
from apps.purchases.models import PurchaseBill, PurchaseReturn
from apps.core.models import AuditLog, SystemSetting

logger = logging.getLogger(__name__)


def format_inr(val):
    try:
        amt = Decimal(str(val or 0))
        return f"₹{amt:,.2f}"
    except Exception:
        return f"₹{val}"


def get_gst_period_dates(year=None, month=None):
    """
    Returns (start_date, end_date, period_label) for the given month/year.
    Defaults to the PREVIOUS calendar month (standard statutory return cycle).
    """
    today = timezone.localdate()
    if year is None or month is None:
        first_of_this_month = today.replace(day=1)
        last_month_end = first_of_this_month - timedelta(days=1)
        year = last_month_end.year
        month = last_month_end.month

    start_date = date(year, month, 1)
    if month == 12:
        end_date = date(year + 1, 1, 1) - timedelta(days=1)
    else:
        end_date = date(year, month + 1, 1) - timedelta(days=1)

    period_label = start_date.strftime("%B %Y")
    return start_date, end_date, period_label, year, month


def compile_monthly_gst_data(year=None, month=None):
    """
    Compiles outward supplies (Sales) and inward supplies (Purchases) for statutory GST returns.
    """
    start_date, end_date, period_label, year, month = get_gst_period_dates(year, month)

    # Non-GST and Cancelled bills are never included in statutory GST returns.
    sales_qs = SalesInvoice.objects.filter(
        invoice_date__gte=start_date,
        invoice_date__lte=end_date,
        is_non_gst=False,
    ).exclude(status__in=["Draft", "Cancelled"]).select_related("customer", "branch")

    purchases_qs = PurchaseBill.objects.filter(
        bill_date__gte=start_date,
        bill_date__lte=end_date,
    ).exclude(stage__in=["Draft", "Cancelled"]).select_related("supplier", "branch")

    # Sales Aggregates (Outward Supplies / GSTR-1)
    outward_taxable = Decimal("0.00")
    outward_cgst = Decimal("0.00")
    outward_sgst = Decimal("0.00")
    outward_igst = Decimal("0.00")
    outward_total_tax = Decimal("0.00")
    sales_rows = []

    for inv in sales_qs:
        taxable = inv.taxable_amount or Decimal("0.00")
        cgst = inv.cgst_amount or Decimal("0.00")
        sgst = inv.sgst_amount or Decimal("0.00")
        igst = inv.igst_amount or Decimal("0.00")
        tax = inv.tax_amount or (cgst + sgst + igst)

        outward_taxable += taxable
        outward_cgst += cgst
        outward_sgst += sgst
        outward_igst += igst
        outward_total_tax += tax

        sales_rows.append({
            "code": inv.code,
            "party": getattr(inv.customer, "name", "Customer"),
            "gstin": getattr(inv.customer, "gstin", "") or "Unregistered",
            "date": str(inv.invoice_date),
            "taxable": taxable,
            "cgst": cgst,
            "sgst": sgst,
            "igst": igst,
            "total_tax": tax,
            "total_amount": inv.total_amount or Decimal("0.00"),
        })

    # Purchases Aggregates (Input Tax Credit / GSTR-2B)
    inward_taxable = Decimal("0.00")
    inward_cgst = Decimal("0.00")
    inward_sgst = Decimal("0.00")
    inward_igst = Decimal("0.00")
    inward_total_tax = Decimal("0.00")
    purchase_rows = []

    for bill in purchases_qs:
        taxable = bill.taxable_amount or Decimal("0.00")
        cgst = bill.cgst_amount or Decimal("0.00")
        sgst = bill.sgst_amount or Decimal("0.00")
        igst = bill.igst_amount or Decimal("0.00")
        tax = bill.tax_amount or (cgst + sgst + igst)

        inward_taxable += taxable
        inward_cgst += cgst
        inward_sgst += sgst
        inward_igst += igst
        inward_total_tax += tax

        purchase_rows.append({
            "code": bill.code,
            "supplier_bill_no": bill.supplier_bill_no,
            "party": getattr(bill.supplier, "name", "Supplier"),
            "gstin": getattr(bill.supplier, "gstin", "") or "Unregistered",
            "date": str(bill.bill_date),
            "taxable": taxable,
            "cgst": cgst,
            "sgst": sgst,
            "igst": igst,
            "total_tax": tax,
            "total_amount": bill.total_amount or Decimal("0.00"),
        })

    # Approved Sales Returns & Standalone Credit Notes reduce outward GST liability
    sales_returns_qs = (
        SalesReturn.objects.filter(
            return_date__gte=start_date,
            return_date__lte=end_date,
            status="Approved",
            invoice__is_non_gst=False,
        )
        .select_related("invoice")
        .prefetch_related("lines")
    )
    for sr in sales_returns_qs:
        sr_total = sr.total_amount or Decimal("0.00")
        sr_tax = sum((ln.tax_amount or Decimal("0.00") for ln in sr.lines.all()), Decimal("0.00"))
        sr_taxable = max(Decimal("0.00"), sr_total - sr_tax)
        is_inter = (getattr(sr.invoice, "igst_amount", Decimal("0.00")) or Decimal("0.00")) > Decimal("0.00")
        outward_taxable -= sr_taxable
        outward_total_tax -= sr_tax
        if is_inter:
            outward_igst -= sr_tax
        else:
            half_tax = (sr_tax / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            outward_cgst -= half_tax
            outward_sgst -= (sr_tax - half_tax)

    standalone_cns = CreditNote.objects.filter(
        note_date__gte=start_date,
        note_date__lte=end_date,
        sales_return__isnull=True,
        status__in=["Adjusted", "Refunded"],
    ).select_related("invoice")
    for cn in standalone_cns:
        if cn.invoice and cn.invoice.is_non_gst:
            continue
        cn_amt = cn.amount or Decimal("0.00")
        cn_tax = Decimal("0.00")
        if cn.invoice and (cn.invoice.total_amount or Decimal("0.00")) > Decimal("0.00") and (cn.invoice.tax_amount or Decimal("0.00")) > Decimal("0.00"):
            cn_tax = (cn_amt * cn.invoice.tax_amount / cn.invoice.total_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            cn_tax = min(cn_tax, cn_amt)
        cn_taxable = max(Decimal("0.00"), cn_amt - cn_tax)
        is_inter = (getattr(cn.invoice, "igst_amount", Decimal("0.00")) or Decimal("0.00")) > Decimal("0.00") if cn.invoice else False
        outward_taxable -= cn_taxable
        outward_total_tax -= cn_tax
        if is_inter:
            outward_igst -= cn_tax
        else:
            half_tax = (cn_tax / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            outward_cgst -= half_tax
            outward_sgst -= (cn_tax - half_tax)

    # Approved Purchase Returns / Debit Notes reduce eligible ITC (GSTR-2B)
    purchase_returns_qs = (
        PurchaseReturn.objects.filter(
            return_date__gte=start_date,
            return_date__lte=end_date,
            status__in=["Approved", "Debit note issued"],
        )
        .select_related("bill")
        .prefetch_related("lines")
    )
    for pr in purchase_returns_qs:
        pr_total = pr.total_amount or Decimal("0.00")
        pr_tax = sum((ln.tax_amount or Decimal("0.00") for ln in pr.lines.all()), Decimal("0.00"))
        pr_taxable = max(Decimal("0.00"), pr_total - pr_tax)
        is_inter = (getattr(pr.bill, "igst_amount", Decimal("0.00")) or Decimal("0.00")) > Decimal("0.00")
        inward_taxable -= pr_taxable
        inward_total_tax -= pr_tax
        if is_inter:
            inward_igst -= pr_tax
        else:
            half_tax = (pr_tax / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            inward_cgst -= half_tax
            inward_sgst -= (pr_tax - half_tax)

    outward_taxable = max(Decimal("0.00"), outward_taxable)
    outward_cgst = max(Decimal("0.00"), outward_cgst)
    outward_sgst = max(Decimal("0.00"), outward_sgst)
    outward_igst = max(Decimal("0.00"), outward_igst)
    outward_total_tax = max(Decimal("0.00"), outward_total_tax)
    inward_taxable = max(Decimal("0.00"), inward_taxable)
    inward_cgst = max(Decimal("0.00"), inward_cgst)
    inward_sgst = max(Decimal("0.00"), inward_sgst)
    inward_igst = max(Decimal("0.00"), inward_igst)
    inward_total_tax = max(Decimal("0.00"), inward_total_tax)

    net_payable = max(Decimal("0.00"), outward_total_tax - inward_total_tax)

    return {
        "period_label": period_label,
        "year": year,
        "month": month,
        "start_date": str(start_date),
        "end_date": str(end_date),
        "outward": {
            "count": len(sales_rows),
            "taxable": outward_taxable,
            "cgst": outward_cgst,
            "sgst": outward_sgst,
            "igst": outward_igst,
            "tax": outward_total_tax,
            "rows": sales_rows,
        },
        "inward": {
            "count": len(purchase_rows),
            "taxable": inward_taxable,
            "cgst": inward_cgst,
            "sgst": inward_sgst,
            "igst": inward_igst,
            "tax": inward_total_tax,
            "rows": purchase_rows,
        },
        "net_tax_payable": net_payable,
    }


def _csv_decimal(val) -> Decimal:
    return Decimal(str(val or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def generate_gstr1_csv(sales_rows):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Invoice Number",
        "Customer Name",
        "Customer GSTIN",
        "Invoice Date",
        "Taxable Value (INR)",
        "CGST (INR)",
        "SGST (INR)",
        "IGST (INR)",
        "Total Tax (INR)",
        "Total Amount (INR)",
    ])
    for r in sales_rows:
        row = [
            r["code"],
            r["party"],
            r["gstin"],
            r["date"],
            _csv_decimal(r["taxable"]),
            _csv_decimal(r["cgst"]),
            _csv_decimal(r["sgst"]),
            _csv_decimal(r["igst"]),
            _csv_decimal(r["total_tax"]),
            _csv_decimal(r["total_amount"]),
        ]
        writer.writerow([sanitize_csv_cell(col) for col in row])
    return output.getvalue()


def generate_gstr3b_csv(summary_data):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Section", "Description", "Taxable Value (INR)", "CGST (INR)", "SGST (INR)", "IGST (INR)", "Total Tax (INR)"])

    out = summary_data["outward"]
    inp = summary_data["inward"]

    rows = [
        [
            "3.1(a)",
            "Outward Taxable Supplies (Sales)",
            _csv_decimal(out["taxable"]),
            _csv_decimal(out["cgst"]),
            _csv_decimal(out["sgst"]),
            _csv_decimal(out["igst"]),
            _csv_decimal(out["tax"]),
        ],
        [
            "4(A)(5)",
            "All Other Input Tax Credit (ITC Available)",
            _csv_decimal(inp["taxable"]),
            _csv_decimal(inp["cgst"]),
            _csv_decimal(inp["sgst"]),
            _csv_decimal(inp["igst"]),
            _csv_decimal(inp["tax"]),
        ],
        [
            "5.1",
            "Net Tax Payable / (Excess Credit)",
            Decimal("0.00"),
            Decimal("0.00"),
            Decimal("0.00"),
            Decimal("0.00"),
            _csv_decimal(summary_data["net_tax_payable"]),
        ],
    ]
    for row in rows:
        writer.writerow([sanitize_csv_cell(col) for col in row])
    return output.getvalue()


def dispatch_monthly_gstr_email(
    recipient_emails=None,
    year=None,
    month=None,
    request_user=None,
    report_type="all",
    custom_subject=None,
    custom_body=None,
    attachments=None,
):
    """
    Compiles GSTR-1 & GSTR-3B data and dispatches an automated HTML report
    with attached CSV/Excel schedules to designated CA/Finance recipients.
    """
    if not gst_registered():
        return {
            "success": False,
            "error": "NOT_GST_REGISTERED",
            "message": "This business is not registered for GST, so there are no GST returns to send.",
        }

    setting = SystemSetting.objects.filter(section="gst").first()
    setting_data = setting.data if setting and setting.data else {}

    if not recipient_emails:
        configured = setting_data.get("gstr_recipient_email", "")
        # No fallback address: a GST return must only go to someone the business chose
        recipient_emails = [e.strip() for e in configured.replace(";", ",").split(",") if e.strip()]

    if isinstance(recipient_emails, str):
        recipient_emails = [e.strip() for e in recipient_emails.replace(";", ",").split(",") if e.strip()]
    else:
        recipient_emails = [str(e).strip() for e in (recipient_emails or []) if str(e).strip()]

    if not recipient_emails:
        return {"success": False, "error": "NO_RECIPIENTS", "message": "No recipient emails configured for GST dispatch."}

    send_to = list(recipient_emails)

    summary = compile_monthly_gst_data(year, month)
    period = summary["period_label"]
    company_name = getattr(settings, "COMPANY_NAME", "Zamirzac Solutions")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "no-reply@zamirzac.com")
    subject = custom_subject or f"Monthly Statutory GST Filing Data ({period}) — {company_name}"

    out = summary["outward"]
    inp = summary["inward"]
    net = summary["net_tax_payable"]

    attached_names = [a[0] for a in (attachments or [])] or [
        f"GSTR1_{period.replace(' ', '_')}.csv",
        f"GSTR3B_Summary_{period.replace(' ', '_')}.csv",
    ]
    attached_list_html = "<br>".join(
        f"{idx}. <code>{fname}</code>" for idx, fname in enumerate(attached_names, 1)
    )
    intro_note_html = ""
    if custom_body:
        import html as html_lib
        safe_note = "<br>".join(html_lib.escape(line) for line in custom_body.splitlines())
        intro_note_html = (
            f'<div style="background:#f1f5f9;padding:12px;border-radius:6px;margin-bottom:16px;'
            f'font-size:13px;color:#334155;">{safe_note}</div>'
        )

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"></head>
    <body style="font-family: 'Segoe UI', Arial, sans-serif; background-color: #f8fafc; margin: 0; padding: 24px; color: #1e293b;">
        <div style="max-width: 650px; margin: 0 auto; background: #ffffff; border-radius: 8px; border: 1px solid #e2e8f0; overflow: hidden; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.05);">
            <!-- Header -->
            <div style="background-color: #1e1b4b; padding: 24px; color: #ffffff;">
                <h2 style="margin: 0; font-size: 20px; font-weight: 700; color: #ffffff;">{company_name}</h2>
                <p style="margin: 4px 0 0 0; font-size: 13px; color: #c7d2fe;">Statutory GST Monthly Summary &middot; Return Period: <strong>{period}</strong></p>
                <p style="margin: 2px 0 0 0; font-size: 11px; color: #a5b4fc;">GSTIN: 32AXDPN2087L1ZB &middot; State: Kerala (32)</p>
            </div>

            <!-- Content -->
            <div style="padding: 24px;">
                <p style="margin: 0 0 16px 0; font-size: 14px;">Dear Chartered Accountant / Finance Team,</p>
                <p style="margin: 0 0 20px 0; font-size: 13px; color: #475569; line-height: 1.5;">
                    Please find attached the compiled GST return schedule(s) for <strong>{period}</strong> ready for filing reconciliation.
                </p>
                {intro_note_html}

                <!-- Summary Cards -->
                <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom: 24px;">
                    <tr>
                        <td width="32%" style="background: #eff6ff; border: 1px solid #bfdbfe; border-radius: 6px; padding: 12px; text-align: center;">
                            <div style="font-size: 11px; font-weight: 600; color: #1e40af; text-transform: uppercase;">Outward Tax (GSTR-1)</div>
                            <div style="font-size: 18px; font-weight: 700; color: #1d4ed8; margin-top: 4px;">{format_inr(out['tax'])}</div>
                            <div style="font-size: 11px; color: #64748b; margin-top: 2px;">{out['count']} invoices</div>
                        </td>
                        <td width="2%"></td>
                        <td width="32%" style="background: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 6px; padding: 12px; text-align: center;">
                            <div style="font-size: 11px; font-weight: 600; color: #166534; text-transform: uppercase;">Eligible ITC (GSTR-2B)</div>
                            <div style="font-size: 18px; font-weight: 700; color: #15803d; margin-top: 4px;">{format_inr(inp['tax'])}</div>
                            <div style="font-size: 11px; color: #64748b; margin-top: 2px;">{inp['count']} bills</div>
                        </td>
                        <td width="2%"></td>
                        <td width="32%" style="background: #fdf2f8; border: 1px solid #fbcfe8; border-radius: 6px; padding: 12px; text-align: center;">
                            <div style="font-size: 11px; font-weight: 600; color: #9d174d; text-transform: uppercase;">Net Tax Payable</div>
                            <div style="font-size: 18px; font-weight: 700; color: #be185d; margin-top: 4px;">{format_inr(net)}</div>
                            <div style="font-size: 11px; color: #64748b; margin-top: 2px;">GSTR-3B</div>
                        </td>
                    </tr>
                </table>

                <!-- Breakdown Table -->
                <table width="100%" cellpadding="8" cellspacing="0" border="0" style="border-collapse: collapse; font-size: 13px; margin-bottom: 24px;">
                    <tr style="background: #f1f5f9; border-bottom: 2px solid #cbd5e1; font-weight: 600; color: #334155;">
                        <th align="left">Head</th>
                        <th align="right">Taxable Amount</th>
                        <th align="right">CGST</th>
                        <th align="right">SGST</th>
                        <th align="right">IGST</th>
                        <th align="right">Total Tax</th>
                    </tr>
                    <tr style="border-bottom: 1px solid #e2e8f0;">
                        <td><strong>Outward Supplies</strong></td>
                        <td align="right">{format_inr(out['taxable'])}</td>
                        <td align="right">{format_inr(out['cgst'])}</td>
                        <td align="right">{format_inr(out['sgst'])}</td>
                        <td align="right">{format_inr(out['igst'])}</td>
                        <td align="right" style="font-weight: 600; color: #1d4ed8;">{format_inr(out['tax'])}</td>
                    </tr>
                    <tr style="border-bottom: 1px solid #e2e8f0;">
                        <td><strong>Inward Eligible ITC</strong></td>
                        <td align="right">{format_inr(inp['taxable'])}</td>
                        <td align="right">{format_inr(inp['cgst'])}</td>
                        <td align="right">{format_inr(inp['sgst'])}</td>
                        <td align="right">{format_inr(inp['igst'])}</td>
                        <td align="right" style="font-weight: 600; color: #15803d;">{format_inr(inp['tax'])}</td>
                    </tr>
                    <tr style="background: #f8fafc; font-weight: 700; color: #0f172a;">
                        <td colspan="5">Net Tax Liability to be paid (Outward − ITC):</td>
                        <td align="right" style="color: #be185d;">{format_inr(net)}</td>
                    </tr>
                </table>

                <div style="background: #f8fafc; border-left: 4px solid #6366f1; padding: 12px; border-radius: 4px; font-size: 12px; color: #475569; margin-bottom: 20px;">
                    <strong>Attached Files:</strong><br>
                    {attached_list_html}
                </div>

                <div style="border-top: 1px solid #e2e8f0; padding-top: 16px; font-size: 11px; color: #94a3b8; text-align: center;">
                    Generated by {company_name} ERP statutory reporting module.
                </div>
            </div>
        </div>
    </body>
    </html>
    """

    plain_content = custom_body or f"""
MONTHLY GST RETURN SUMMARY: {period}
{company_name} · GSTIN: 32AXDPN2087L1ZB

Dear Team,
Attached are the monthly GST return schedules for {period}.

SUMMARY:
- Outward Taxable Supplies (GSTR-1): {format_inr(out['taxable'])} | Tax: {format_inr(out['tax'])} ({out['count']} invoices)
- Eligible Input Tax Credit (GSTR-2B): {format_inr(inp['taxable'])} | Tax: {format_inr(inp['tax'])} ({inp['count']} bills)
- Net Tax Payable (GSTR-3B): {format_inr(net)}

Please review the attached schedules for statutory filing.
    """.strip()

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=plain_content,
            from_email=from_email,
            to=send_to,
        )
        msg.attach_alternative(html_content, "text/html")

        if attachments:
            for fname, content, mimetype in attachments:
                msg.attach(fname, content, mimetype)
        else:
            gstr1_csv = generate_gstr1_csv(out["rows"])
            msg.attach(f"GSTR1_{period.replace(' ', '_')}.csv", gstr1_csv, "text/csv")

            gstr3b_csv = generate_gstr3b_csv(summary)
            msg.attach(f"GSTR3B_Summary_{period.replace(' ', '_')}.csv", gstr3b_csv, "text/csv")

        msg.send(fail_silently=False)

        logger.info("Successfully dispatched GST email (%s) for %s to %s", report_type, period, send_to)
        AuditLog.objects.create(
            user=request_user if getattr(request_user, "is_authenticated", False) else None,
            user_name=getattr(request_user, "name", str(request_user)) if request_user else "System",
            action="GSTR_REPORT_EMAILED",
            module="GST",
            record=f"GST-{report_type.upper()}-{period}",
            description=f"{report_type.upper()} statements for {period} (Net payable: {format_inr(net)}) emailed to {', '.join(recipient_emails)}",
        )
        return {
            "success": True,
            "period": period,
            "report_type": report_type,
            "recipients": recipient_emails,
            "dispatched_to": send_to,
            "attachments": attached_names,
            "net_tax_payable": str(net),
            "message": f"GST return email for {period} dispatched successfully to {', '.join(recipient_emails)}.",
        }
    except Exception as exc:
        logger.exception("Failed to dispatch monthly GSTR email for %s: %s", period, exc)
        return {
            "success": False,
            "error": "EMAIL_DISPATCH_FAILED",
            "message": f"Could not dispatch GSTR email: {str(exc)}",
        }
