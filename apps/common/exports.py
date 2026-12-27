"""
Shared CSV, Excel (.xlsx), and PDF (.pdf) export builders for Zamirzac Solutions ERP.
Reuses apps.common.utils sanitization helpers and adheres strictly to AI_DEVELOPMENT_RULES.md.
"""

from __future__ import annotations

import csv
import io
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Sequence
from xml.sax.saxutils import escape as xml_escape

from django.http import HttpResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, A5, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Image as RLImage, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from apps.common.gst import gst_registered, sales_invoice_title
from apps.common.utils import sanitize_csv_cell, sanitize_csv_filename

_NAVY = colors.HexColor("#13213F")
_BLUE = colors.HexColor("#1E40AF")
_SLATE = colors.HexColor("#475569")
_MUTED_BG = colors.HexColor("#F8FAFC")
_ALT_ROW = colors.HexColor("#F1F5F9")
_BORDER = colors.HexColor("#CBD5E1")


def _resolve_pagesize(paper_size: str = "A4", use_landscape: bool = False):
    base = A5 if (paper_size or "A4").strip().upper() == "A5" else A4
    return landscape(base) if use_landscape else base


def _inr_to_words(amount: Decimal | float | int) -> str:
    """Convert numeric INR amount into Indian numbering words (Crore, Lakh, Thousand)."""
    try:
        amt = int(round(float(amount or 0)))
    except Exception:
        return "Zero Rupees only"
    if amt == 0:
        return "Zero Rupees only"
    ones = [
        "", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
        "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
        "Seventeen", "Eighteen", "Nineteen",
    ]
    tens = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]

    def _two(n: int) -> str:
        if n < 20:
            return ones[n]
        return f"{tens[n // 10]} {ones[n % 10]}".strip()

    def _three(n: int) -> str:
        if n >= 100:
            rest = n % 100
            return f"{ones[n // 100]} Hundred" + (f" {_two(rest)}" if rest else "")
        return _two(n)

    parts = []
    if amt >= 10000000:
        parts.append(f"{_two(amt // 10000000)} Crore")
        amt %= 10000000
    if amt >= 100000:
        parts.append(f"{_two(amt // 100000)} Lakh")
        amt %= 100000
    if amt >= 1000:
        parts.append(f"{_two(amt // 1000)} Thousand")
        amt %= 1000
    if amt > 0:
        parts.append(_three(amt))
    return " ".join(p for p in parts if p).strip() + " Rupees only"


def get_business_template_settings() -> dict[str, Any]:
    """Fetch Company + SystemSetting('business') template details for invoice PDFs."""
    from apps.core.models import Company, SystemSetting

    meta = get_company_export_meta()
    company = Company.objects.first()
    setting = SystemSetting.objects.filter(section="business").first()
    sdata = setting.data if setting and isinstance(setting.data, dict) else {}
    logo_path = ""
    if company and getattr(company, "logo", None):
        try:
            logo_path = company.logo.path
        except Exception:
            logo_path = ""
    return {
        **meta,
        "logo_path": logo_path,
        "billing_address": sdata.get("billing_address") or meta.get("location", ""),
        "shipping_address": sdata.get("shipping_address") or meta.get("location", ""),
        "bank_name": sdata.get("bank_name") or "",
        "bank_account_number": sdata.get("bank_account_number") or "",
        "bank_ifsc": sdata.get("bank_ifsc") or "",
        "bank_details": sdata.get("bank_details") or "",
        "upi_id": sdata.get("upi_id") or "",
        "footer_note": sdata.get("footer_note") or "Thanks for doing business with us!",
        "authorized_signatory_label": sdata.get("authorized_signatory_label") or "Authorized Signatory",
        "transport_field_5_label": sdata.get("transport_field_5_label") or "Tracking / Ref",
        "default_paper_size": sdata.get("default_paper_size") or "A4",
        "show_previous_balance_default": sdata.get("show_previous_balance_default", True),
    }


def get_company_export_meta() -> dict[str, str]:
    """Fetch singleton Company metadata with safe fallbacks for print/PDF letterheads."""
    from apps.core.models import Company

    company = Company.objects.first()
    if company is None:
        return {
            "name": "Zamirzac Solutions",
            "legal_name": "Zamirzac Solutions",
            "gstin": "",
            "email": "info@zamirzac.com",
            "phone": "",
            "location": "Calicut, Kerala, India",
            "state": "Kerala",
            "state_code": "32",
            "financial_year": "FY 2026-27",
        }
    return {
        "name": company.name or "Zamirzac Solutions",
        "legal_name": company.legal_name or company.name or "Zamirzac Solutions",
        "gstin": (company.gstin or "") if gst_registered() else "",
        "email": company.email or "",
        "phone": company.phone or "",
        "location": company.location or "",
        "state": company.state or "",
        "state_code": company.state_code or "",
        "financial_year": company.financial_year or "",
    }


def fmt_inr_pdf(val: Any) -> str:
    """Format monetary values cleanly for PDF (uses Rs. for universal Type1 font compatibility)."""
    if val in (None, ""):
        return "Rs. 0.00"
    try:
        amt = Decimal(str(val))
        return f"Rs. {amt:,.2f}"
    except Exception:
        return f"Rs. {val}"


def _stringify_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    return str(value)


def _is_numeric(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _apply_download_headers(response: HttpResponse, filename: str, default_ext: str) -> HttpResponse:
    safe_name = sanitize_csv_filename(filename, default=f"export.{default_ext}")
    if not safe_name.lower().endswith(f".{default_ext.lower()}"):
        safe_name = f"{safe_name}.{default_ext}"
    response["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    response["Cache-Control"] = "no-store, private"
    response["Pragma"] = "no-cache"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def build_csv_response(
    headers: Sequence[str],
    rows: Iterable[Sequence[Any]],
    filename: str,
    totals: Sequence[Any] | None = None,
) -> HttpResponse:
    """Return a UTF-8 BOM CSV HttpResponse with formula-injection neutralization."""
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow([sanitize_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow([sanitize_csv_cell(cell) for cell in row])
    if totals:
        writer.writerow([sanitize_csv_cell(cell) for cell in totals])

    response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
    return _apply_download_headers(response, filename, "csv")


def build_xlsx_response(
    sheet_name: str,
    headers: Sequence[str],
    rows: Iterable[Sequence[Any]],
    filename: str,
    title: str = "",
    subtitle: str = "",
    totals: Sequence[Any] | None = None,
) -> HttpResponse:
    """Return a real .xlsx Excel workbook HttpResponse via openpyxl."""
    wb = Workbook()
    ws = wb.active
    clean_sheet = "".join(ch for ch in (sheet_name or "Export") if ch not in r'[]:*?/\ ')[:31] or "Export"
    ws.title = clean_sheet

    header_fill = PatternFill(start_color="13213F", end_color="13213F", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    title_font = Font(bold=True, color="13213F", size=13)
    sub_font = Font(color="475569", size=9)
    total_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    total_font = Font(bold=True, color="0F172A", size=10)
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    current_row = 1
    col_count = max(len(headers), 1)

    if title:
        ws.cell(row=current_row, column=1, value=str(sanitize_csv_cell(title))).font = title_font
        if col_count > 1:
            ws.merge_cells(start_row=current_row, start_column=1, end_row=current_row, end_column=col_count)
        current_row += 1
    if subtitle:
        ws.cell(row=current_row, column=1, value=str(sanitize_csv_cell(subtitle))).font = sub_font
        if col_count > 1:
            ws.merge_cells(start_row=current_row, start_column=1, end_row=current_row, end_column=col_count)
        current_row += 1
    if title or subtitle:
        current_row += 1

    header_row_idx = current_row
    col_widths = [max(len(str(h)), 10) for h in headers]

    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=header_row_idx, column=col_idx, value=str(sanitize_csv_cell(header)))
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center", horizontal="left", wrap_text=True)
        cell.border = border
    ws.row_dimensions[header_row_idx].height = 24
    ws.freeze_panes = f"A{header_row_idx + 1}"

    data_row_idx = header_row_idx + 1
    for row in rows:
        for col_idx, raw_val in enumerate(row, start=1):
            if _is_numeric(raw_val):
                excel_val: Any = float(raw_val) if isinstance(raw_val, Decimal) else raw_val
                cell = ws.cell(row=data_row_idx, column=col_idx, value=excel_val)
                if isinstance(raw_val, (float, Decimal)):
                    cell.number_format = "#,##0.00"
                cell.alignment = Alignment(horizontal="right", vertical="center")
                display_len = len(f"{excel_val:,.2f}" if isinstance(raw_val, (float, Decimal)) else str(excel_val))
            else:
                text_val = sanitize_csv_cell(_stringify_cell(raw_val))
                cell = ws.cell(row=data_row_idx, column=col_idx, value=text_val)
                cell.alignment = Alignment(horizontal="left", vertical="center")
                display_len = len(str(text_val))
            cell.border = border
            if col_idx - 1 < len(col_widths):
                col_widths[col_idx - 1] = min(max(col_widths[col_idx - 1], display_len + 3), 42)
        data_row_idx += 1

    if totals:
        for col_idx, raw_val in enumerate(totals, start=1):
            if _is_numeric(raw_val):
                excel_val = float(raw_val) if isinstance(raw_val, Decimal) else raw_val
                cell = ws.cell(row=data_row_idx, column=col_idx, value=excel_val)
                if isinstance(raw_val, (float, Decimal)):
                    cell.number_format = "#,##0.00"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            else:
                cell = ws.cell(row=data_row_idx, column=col_idx, value=sanitize_csv_cell(_stringify_cell(raw_val)))
                cell.alignment = Alignment(horizontal="left", vertical="center")
            cell.fill = total_fill
            cell.font = total_font
            cell.border = border

    for idx, width in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width + 2

    buf = io.BytesIO()
    wb.save(buf)
    response = HttpResponse(
        buf.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    return _apply_download_headers(response, filename, "xlsx")


def _pdf_page_footer(company_name: str):
    def draw_footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(_SLATE)
        canvas.drawString(doc.leftMargin, 10 * mm, f"{company_name} · System-generated document")
        canvas.drawRightString(doc.pagesize[0] - doc.rightMargin, 10 * mm, f"Page {doc.page}")
        canvas.restoreState()

    return draw_footer


def build_table_pdf_response(
    title: str,
    subtitle: str,
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    filename: str,
    totals: Sequence[Any] | None = None,
    company_info: dict[str, str] | None = None,
    landscape_mode: bool | None = None,
    paper_size: str = "A4",
) -> HttpResponse:
    """Render an A4 or A5 tabular report/export PDF via ReportLab."""
    meta = company_info or get_company_export_meta()
    use_landscape = landscape_mode if landscape_mode is not None else len(headers) > 6
    pagesize = _resolve_pagesize(paper_size, use_landscape)
    is_a5 = (paper_size or "A4").strip().upper() == "A5"
    margin_lr = (8 if is_a5 else 12) * mm

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=pagesize,
        leftMargin=margin_lr,
        rightMargin=margin_lr,
        topMargin=(10 if is_a5 else 14) * mm,
        bottomMargin=(12 if is_a5 else 16) * mm,
        title=str(title),
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ERPTitle", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=14, textColor=_NAVY, spaceAfter=2
    )
    meta_style = ParagraphStyle(
        "ERPMeta", parent=styles["Normal"], fontName="Helvetica", fontSize=8.5, textColor=_SLATE, leading=11
    )
    th_style = ParagraphStyle(
        "ERPTh", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8, textColor=colors.white, leading=10
    )
    td_style = ParagraphStyle(
        "ERPTd", parent=styles["Normal"], fontName="Helvetica", fontSize=8, textColor=colors.HexColor("#0F172A"), leading=10
    )
    td_right = ParagraphStyle("ERPTdRight", parent=td_style, alignment=2)
    td_bold = ParagraphStyle("ERPTdBold", parent=td_style, fontName="Helvetica-Bold")
    td_bold_right = ParagraphStyle("ERPTdBoldRight", parent=td_bold, alignment=2)

    story = []
    company_line = meta["name"]
    sub_parts = [p for p in [meta.get("location"), f"GSTIN {meta['gstin']}" if meta.get("gstin") else "", meta.get("email")] if p]
    story.append(Paragraph(xml_escape(company_line), ParagraphStyle("Co", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=11, textColor=_NAVY)))
    if sub_parts:
        story.append(Paragraph(xml_escape(" · ".join(sub_parts)), meta_style))
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph(xml_escape(str(title)), title_style))
    if subtitle:
        story.append(Paragraph(xml_escape(str(subtitle)), meta_style))
    story.append(Spacer(1, 4 * mm))

    col_count = max(len(headers), 1)
    avail_width = pagesize[0] - doc.leftMargin - doc.rightMargin
    col_widths = [avail_width / col_count] * col_count

    table_data: list[list[Any]] = [[Paragraph(xml_escape(str(h)), th_style) for h in headers]]
    for r in rows:
        rendered = []
        for cell in r:
            style = td_right if _is_numeric(cell) else td_style
            rendered.append(Paragraph(xml_escape(_stringify_cell(cell)), style))
        table_data.append(rendered)

    if not rows:
        empty_row = [Paragraph("No records found", td_style)] + [Paragraph("", td_style)] * (col_count - 1)
        table_data.append(empty_row)

    if totals:
        total_cells = []
        for cell in totals:
            style = td_bold_right if _is_numeric(cell) else td_bold
            total_cells.append(Paragraph(xml_escape(_stringify_cell(cell)), style))
        table_data.append(total_cells)

    tbl = Table(table_data, colWidths=col_widths, repeatRows=1)
    ts = TableStyle(
        [
            ("BACKGROUND", (0, 0), (-1, 0), _NAVY),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("GRID", (0, 0), (-1, -1), 0.4, _BORDER),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, _ALT_ROW]),
        ]
    )
    if totals:
        ts.add("BACKGROUND", (0, -1), (-1, -1), _MUTED_BG)
        ts.add("LINEABOVE", (0, -1), (-1, -1), 1, _NAVY)
    tbl.setStyle(ts)
    story.append(tbl)

    doc.build(story, onFirstPage=_pdf_page_footer(company_line), onLaterPages=_pdf_page_footer(company_line))
    response = HttpResponse(buf.getvalue(), content_type="application/pdf")
    return _apply_download_headers(response, filename, "pdf")


def build_document_pdf_response(
    *,
    doc_title: str,
    doc_number: str,
    doc_date: str,
    status_label: str,
    party_heading: str,
    party_lines: Sequence[str],
    meta_pairs: Sequence[tuple[str, str]],
    columns: Sequence[tuple[str, float, str]],
    line_rows: Sequence[Sequence[Any]],
    totals_rows: Sequence[tuple[str, str, bool]],
    filename: str,
    company_info: dict[str, str] | None = None,
    notes: str = "",
    paper_size: str = "A4",
    record_codes: Sequence[str] | None = None,
) -> HttpResponse:
    """
    Render a standardized A4 or A5 business voucher PDF (Quotation, PO, Bill, Receipt, etc.).
    """
    meta = company_info or get_company_export_meta()
    is_a5 = (paper_size or "A4").strip().upper() == "A5"
    pagesize = _resolve_pagesize(paper_size, False)
    m_lr = (8 if is_a5 else 14) * mm
    m_t = (9 if is_a5 else 14) * mm
    m_b = (12 if is_a5 else 18) * mm
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=pagesize,
        leftMargin=m_lr,
        rightMargin=m_lr,
        topMargin=m_t,
        bottomMargin=m_b,
        title=f"{doc_title} {doc_number}",
    )
    avail = pagesize[0] - doc.leftMargin - doc.rightMargin
    styles = getSampleStyleSheet()
    f_base = 7.0 if is_a5 else 8.5

    h_co = ParagraphStyle("DocCo", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=11 if is_a5 else 14, textColor=_NAVY, leading=13 if is_a5 else 17)
    h_doc = ParagraphStyle("DocType", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=11.5 if is_a5 else 15, textColor=_NAVY, alignment=2, leading=14 if is_a5 else 18)
    s_small = ParagraphStyle("DocSmall", parent=styles["Normal"], fontName="Helvetica", fontSize=f_base, textColor=_SLATE, leading=f_base + 2.5)
    s_small_r = ParagraphStyle("DocSmallR", parent=s_small, alignment=2)
    s_lbl = ParagraphStyle("DocLbl", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=6.5 if is_a5 else 8, textColor=_SLATE, leading=9 if is_a5 else 10)
    s_val = ParagraphStyle("DocVal", parent=styles["Normal"], fontName="Helvetica", fontSize=7.2 if is_a5 else 9, textColor=colors.HexColor("#0F172A"), leading=9.5 if is_a5 else 12)
    s_val_b = ParagraphStyle("DocValB", parent=s_val, fontName="Helvetica-Bold")
    s_th = ParagraphStyle("DocTh", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=f_base, textColor=colors.white, leading=f_base + 2.5)
    s_th_r = ParagraphStyle("DocThR", parent=s_th, alignment=2)
    s_td = ParagraphStyle("DocTd", parent=styles["Normal"], fontName="Helvetica", fontSize=f_base, textColor=colors.HexColor("#0F172A"), leading=f_base + 2.5)
    s_td_r = ParagraphStyle("DocTdR", parent=s_td, alignment=2)

    story = []

    co_sub = "<br/>".join(
        xml_escape(p)
        for p in [
            meta.get("location", ""),
            " · ".join(x for x in [f"GSTIN: {meta['gstin']}" if meta.get("gstin") else "", meta.get("phone", ""), meta.get("email", "")] if x),
        ]
        if p
    )
    doc_sub = "<br/>".join(
        xml_escape(p) for p in [f"Number: {doc_number}", f"Date: {doc_date}", f"Status: {status_label}"] if p
    )
    header_tbl = Table(
        [[Paragraph(xml_escape(meta["name"]) + (f"<br/><font size='8.5' color='#475569'>{co_sub}</font>" if co_sub else ""), h_co),
          Paragraph(xml_escape(doc_title.upper()) + f"<br/><font size='9' color='#334155'>{doc_sub}</font>", h_doc)]],
        colWidths=[avail * 0.58, avail * 0.42],
    )
    header_tbl.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LINEBELOW", (0, 0), (-1, 0), 1.5, _NAVY),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    story.append(header_tbl)
    story.append(Spacer(1, 5 * mm))

    party_html = "<br/>".join(xml_escape(line) for line in party_lines if line)
    meta_html = "<br/>".join(f"<b>{xml_escape(k)}:</b> {xml_escape(v)}" for k, v in meta_pairs if v)
    info_tbl = Table(
        [
            [Paragraph(xml_escape(party_heading.upper()), s_lbl), Paragraph("DOCUMENT DETAILS", s_lbl)],
            [Paragraph(party_html or "-", s_val), Paragraph(meta_html or "-", s_val)],
        ],
        colWidths=[avail * 0.55, avail * 0.45],
    )
    info_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), _MUTED_BG),
                ("BOX", (0, 0), (-1, -1), 0.5, _BORDER),
                ("LINEBELOW", (0, 0), (-1, 0), 0.4, _BORDER),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 7),
                ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ]
        )
    )
    story.append(info_tbl)
    story.append(Spacer(1, 5 * mm))

    total_weight = sum(w for _, w, _ in columns) or 1.0
    col_widths = [avail * (w / total_weight) for _, w, _ in columns]
    th_row = [Paragraph(xml_escape(h), s_th_r if align == "right" else s_th) for h, _, align in columns]
    item_rows: list[list[Any]] = [th_row]
    for r in line_rows:
        cells = []
        for idx, (_, _, align) in enumerate(columns):
            val = r[idx] if idx < len(r) else ""
            cells.append(Paragraph(xml_escape(_stringify_cell(val)), s_td_r if align == "right" else s_td))
        item_rows.append(cells)

    lines_tbl = Table(item_rows, colWidths=col_widths, repeatRows=1)
    lines_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), _NAVY),
                ("GRID", (0, 0), (-1, -1), 0.4, _BORDER),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, _ALT_ROW]),
            ]
        )
    )
    story.append(lines_tbl)
    story.append(Spacer(1, 5 * mm))

    if totals_rows:
        tot_data = []
        tot_styles = [
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("BOX", (0, 0), (-1, -1), 0.5, _BORDER),
        ]
        for idx, (lbl, val, is_grand) in enumerate(totals_rows):
            if is_grand:
                l_style = ParagraphStyle("GTL", parent=s_val_b, textColor=colors.white)
                v_style = ParagraphStyle("GTV", parent=s_val_b, textColor=colors.white, alignment=2)
                tot_styles.append(("BACKGROUND", (0, idx), (-1, idx), _NAVY))
            else:
                l_style = s_small
                v_style = s_small_r
            tot_data.append([Paragraph(xml_escape(lbl), l_style), Paragraph(xml_escape(val), v_style)])

        tot_tbl = Table(tot_data, colWidths=[avail * 0.25, avail * 0.20])
        tot_tbl.setStyle(TableStyle(tot_styles))
        wrapper = Table([["", tot_tbl]], colWidths=[avail * 0.55, avail * 0.45])
        wrapper.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))
        story.append(wrapper)
        story.append(Spacer(1, 6 * mm))

    if notes:
        story.append(Paragraph("<b>Notes:</b> " + xml_escape(notes), s_small))
        story.append(Spacer(1, 6 * mm))

    sig_tbl = Table(
        [[Paragraph("This is a computer-generated document.", s_small), Paragraph("Authorized Signatory", s_small_r)]],
        colWidths=[avail * 0.65, avail * 0.35],
    )
    sig_tbl.setStyle(TableStyle([("LINEABOVE", (1, 0), (1, 0), 0.6, _SLATE), ("TOPPADDING", (0, 0), (-1, -1), 6)]))
    story.append(sig_tbl)

    codes_to_lookup = [c for c in [doc_number, *(record_codes or [])] if c]
    _append_attached_images_to_story(story, codes_to_lookup, avail, s_small)

    doc.build(story, onFirstPage=_pdf_page_footer(meta["name"]), onLaterPages=_pdf_page_footer(meta["name"]))
    response = HttpResponse(buf.getvalue(), content_type="application/pdf")
    return _apply_download_headers(response, filename, "pdf")


def render_gst_voucher_pdf(
    doc_obj,
    *,
    doc_title: str,
    doc_date: Any,
    status_label: str,
    party,
    party_heading: str,
    meta_pairs: Sequence[tuple[str, str]],
    filename: str,
    extra_totals: Sequence[tuple[str, str, bool]] | None = None,
    paper_size: str = "A4",
) -> HttpResponse:
    """Shared PDF builder for line-based GST vouchers (Quotations, SOs, Invoices, POs, Bills)."""
    party_lines = []
    if party:
        party_lines.append(getattr(party, "name", "") or "-")
        addr_parts = [getattr(party, "address", ""), getattr(party, "city", ""), getattr(party, "state", "")]
        addr = ", ".join(p for p in addr_parts if p)
        if addr:
            party_lines.append(addr)
        if getattr(party, "gstin", None):
            party_lines.append(f"GSTIN: {party.gstin}")
        contact = " · ".join(x for x in [getattr(party, "phone", ""), getattr(party, "email", "")] if x)
        if contact:
            party_lines.append(contact)

    columns = [
        ("#", 0.5, "right"),
        ("Item / Description", 3.5, "left"),
        ("Qty", 0.8, "right"),
        ("Rate", 1.2, "right"),
        ("Disc %", 0.8, "right"),
        ("Tax %", 0.8, "right"),
        ("Line Total", 1.4, "right"),
    ]
    # Purchase documents keep the supplier's GST even when this business is not registered
    hide_tax = not gst_registered() and doc_obj._meta.app_label == "sales"
    line_rows = []
    for idx, ln in enumerate(doc_obj.lines.all(), start=1):
        item_name = getattr(getattr(ln, "item", None), "name", "") or ""
        desc = getattr(ln, "description", "") or ""
        label = f"{item_name} — {desc}".strip(" —") if item_name and desc and item_name != desc else (desc or item_name or "Item")
        line_rows.append(
            [
                str(idx),
                label,
                f"{getattr(ln, 'quantity', 0):.2f}",
                fmt_inr_pdf(getattr(ln, "unit_price", 0)),
                f"{getattr(ln, 'discount_percentage', 0):.1f}%",
                f"{getattr(ln, 'tax_rate', 0):.1f}%",
                fmt_inr_pdf(getattr(ln, "line_total", 0)),
            ]
        )
    if not line_rows:
        line_rows.append(["-", "No line items", "", "", "", "", ""])
    if hide_tax:
        columns = [c for c in columns if c[0] != "Tax %"]
        line_rows = [row[:5] + row[6:] for row in line_rows]

    taxable = getattr(doc_obj, "taxable_amount", None) or Decimal("0.00")
    cgst = getattr(doc_obj, "cgst_amount", None) or Decimal("0.00")
    sgst = getattr(doc_obj, "sgst_amount", None) or Decimal("0.00")
    igst = getattr(doc_obj, "igst_amount", None) or Decimal("0.00")
    tax_amt = getattr(doc_obj, "tax_amount", None) or (cgst + sgst + igst)
    total = getattr(doc_obj, "total_amount", None) or Decimal("0.00")

    totals_rows: list[tuple[str, str, bool]] = [("Sub Total" if hide_tax else "Taxable Value", fmt_inr_pdf(taxable), False)]
    if igst > Decimal("0.00"):
        totals_rows.append(("IGST", fmt_inr_pdf(igst), False))
    else:
        if cgst > Decimal("0.00"):
            totals_rows.append(("CGST", fmt_inr_pdf(cgst), False))
        if sgst > Decimal("0.00"):
            totals_rows.append(("SGST", fmt_inr_pdf(sgst), False))
        if cgst == 0 and sgst == 0 and tax_amt > 0:
            totals_rows.append(("Tax", fmt_inr_pdf(tax_amt), False))
    round_off = total - (taxable + tax_amt)
    if round_off != Decimal("0.00") and abs(round_off) < Decimal("1.00"):
        totals_rows.append(("Round Off", fmt_inr_pdf(round_off), False))
    totals_rows.append(("Grand Total", fmt_inr_pdf(total), True))
    if extra_totals:
        totals_rows.extend(extra_totals)

    extra_refs = [
        ref for ref in [getattr(doc_obj, "supplier_bill_no", None)] if ref
    ]
    return build_document_pdf_response(
        doc_title=doc_title,
        doc_number=getattr(doc_obj, "code", str(doc_obj.pk)),
        doc_date=str(doc_date or ""),
        status_label=str(status_label or ""),
        party_heading=party_heading,
        party_lines=party_lines,
        meta_pairs=meta_pairs,
        columns=columns,
        line_rows=line_rows,
        totals_rows=totals_rows,
        filename=filename,
        notes=getattr(doc_obj, "notes", "") or "",
        paper_size=paper_size,
        record_codes=extra_refs,
    )


def _append_attached_images_to_story(
    story: list[Any],
    record_codes: Sequence[str],
    avail_width: float,
    caption_style: ParagraphStyle,
) -> None:
    """Embed attached CompanyDocument image copies onto the voucher/invoice PDF when present."""
    import os
    from apps.core.models import CompanyDocument
    from django.db.models import Q

    clean_codes = [str(c).strip() for c in record_codes if str(c).strip()]
    if not clean_codes:
        return

    q_filter = Q()
    for code in clean_codes:
        q_filter |= Q(related_record__iexact=code)

    docs = list(
        CompanyDocument.objects.filter(q_filter, file_type="Image")
        .exclude(file="")
        .order_by("id")[:4]
    )
    valid_imgs: list[tuple[str, str]] = []
    for d in docs:
        try:
            fpath = d.file.path if d.file else ""
            if fpath and os.path.exists(fpath):
                valid_imgs.append((d.name, fpath))
        except Exception:
            continue

    if not valid_imgs:
        return

    story.append(Spacer(1, 5 * mm))
    story.append(Paragraph("<b>Attached Supporting Images:</b>", caption_style))
    story.append(Spacer(1, 2 * mm))
    max_w = min(avail_width * 0.48, 85 * mm)
    max_h = 58 * mm
    cells: list[Any] = []
    for name, fpath in valid_imgs:
        try:
            rl_img = RLImage(fpath, width=max_w, height=max_h, kind="proportional")
            cell_tbl = Table(
                [[rl_img], [Paragraph(xml_escape(name), caption_style)]],
                colWidths=[max_w + 4 * mm],
            )
            cell_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (0, 0), (-1, -1), "CENTER")]))
            cells.append(cell_tbl)
        except Exception:
            continue

    for idx in range(0, len(cells), 2):
        row = cells[idx : idx + 2]
        if len(row) == 1:
            row.append("")
        grid = Table([row], colWidths=[avail_width * 0.5, avail_width * 0.5])
        grid.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
        story.append(grid)


def render_reference_sales_invoice_pdf(
    inv,
    *,
    filename: str,
    paper_size: str = "A4",
    show_previous_balance: bool | None = None,
) -> HttpResponse:
    """
    Renders the structured Tax Invoice / Invoice PDF matching the client reference layout
    in Zamirzac Blue theme (without the Acknowledgement section), supporting A4 & A5.
    """
    import os

    tpl = get_business_template_settings()
    is_a5 = (paper_size or tpl.get("default_paper_size") or "A4").strip().upper() == "A5"
    pagesize = _resolve_pagesize("A5" if is_a5 else "A4", False)
    m_lr = (7 if is_a5 else 10) * mm
    m_tb = (8 if is_a5 else 10) * mm

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=pagesize,
        leftMargin=m_lr,
        rightMargin=m_lr,
        topMargin=m_tb,
        bottomMargin=(11 if is_a5 else 14) * mm,
        title=f"Invoice {inv.code}",
    )
    avail = pagesize[0] - doc.leftMargin - doc.rightMargin
    styles = getSampleStyleSheet()
    blue_hdr = _BLUE
    dark = colors.HexColor("#0F172A")

    fs = 6.2 if is_a5 else 7.6
    fs_sm = 5.8 if is_a5 else 7.0
    pad_v = 2.2 if is_a5 else 3.5
    pad_h = 2.5 if is_a5 else 4.0

    s_title = ParagraphStyle("InvTitle", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=10 if is_a5 else 12, alignment=1, textColor=dark)
    s_co_h = ParagraphStyle("InvCoH", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8.5 if is_a5 else 10.5, alignment=2, textColor=dark, leading=11 if is_a5 else 13)
    s_co_sub = ParagraphStyle("InvCoSub", parent=styles["Normal"], fontName="Helvetica", fontSize=fs_sm, alignment=2, textColor=dark, leading=fs_sm + 2)
    s_th = ParagraphStyle("InvTh", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=fs_sm, textColor=colors.white, leading=fs_sm + 2)
    s_th_r = ParagraphStyle("InvThR", parent=s_th, alignment=2)
    s_td = ParagraphStyle("InvTd", parent=styles["Normal"], fontName="Helvetica", fontSize=fs, textColor=dark, leading=fs + 2)
    s_td_b = ParagraphStyle("InvTdB", parent=s_td, fontName="Helvetica-Bold")
    s_td_r = ParagraphStyle("InvTdR", parent=s_td, alignment=2)
    s_td_rb = ParagraphStyle("InvTdRB", parent=s_td_b, alignment=2)

    story = []
    doc_heading = sales_invoice_title(inv)
    plain_invoice = doc_heading == "Invoice"  # no GST columns or tax breakdown
    story.append(Paragraph(xml_escape(doc_heading), s_title))
    story.append(Spacer(1, 2 * mm))

    # Header block: Logo left + Company Details right
    logo_cell: Any = Paragraph(f"<b>{xml_escape(tpl['name'])}</b>", ParagraphStyle("LAlt", parent=s_td_b, fontSize=9 if is_a5 else 11, textColor=blue_hdr))
    if tpl.get("logo_path") and os.path.exists(tpl["logo_path"]):
        try:
            img_size = (16 if is_a5 else 24) * mm
            logo_cell = RLImage(tpl["logo_path"], width=img_size, height=img_size, kind="proportional")
        except Exception:
            pass

    co_lines = [
        f"Billing Address:- {tpl['billing_address']}" if tpl.get("billing_address") else "",
        f"Shipping Address:- {tpl['shipping_address']}" if tpl.get("shipping_address") and tpl["shipping_address"] != tpl.get("billing_address") else "",
        " ".join(x for x in [f"Phone no.: {tpl['phone']}" if tpl.get("phone") else "", f"Email: {tpl['email']}" if tpl.get("email") else ""] if x),
        " ".join(x for x in [f"GSTIN: {tpl['gstin']}," if tpl.get("gstin") else "", f"State: {tpl['state_code']}-{tpl['state']}" if tpl.get("state") else ""] if x),
    ]
    co_right_html = f"<b>{xml_escape(tpl['name'].upper())}</b><br/>" + "<br/>".join(xml_escape(l) for l in co_lines if l)
    hdr_tbl = Table([[logo_cell, Paragraph(co_right_html, s_co_sub)]], colWidths=[avail * 0.24, avail * 0.76])
    hdr_tbl.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.6, _BORDER),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(hdr_tbl)

    # 4-Column grid: Bill To | Ship To | Transportation Details | Invoice Details
    cust = inv.customer
    cust_addr = ", ".join(p for p in [getattr(cust, "address", ""), getattr(cust, "city", ""), getattr(cust, "state", "")] if p)
    bill_to_lines = [f"<b>{xml_escape(getattr(cust, 'name', '') or '-')}</b>"]
    if cust_addr:
        bill_to_lines.append(xml_escape(cust_addr))
    if getattr(cust, "phone", None):
        bill_to_lines.append(f"Contact No. : {xml_escape(cust.phone)}")
    if getattr(cust, "gstin", None):
        bill_to_lines.append(f"GSTIN : {xml_escape(cust.gstin)}")
    if getattr(cust, "state", None):
        sc = getattr(cust, "state_code", "") or ""
        bill_to_lines.append(f"State: {xml_escape(f'{sc}-{cust.state}'.strip('-'))}")

    ship_addr = (getattr(inv, "ship_to_address", "") or "").strip() or cust_addr or "-"
    t_name = (getattr(getattr(inv, "transporter", None), "name", "") or getattr(inv, "transport_name", "") or "").strip()
    del_mode = (getattr(inv, "delivery_mode", "") or "").strip()
    del_person = (getattr(inv, "delivery_person", "") or "").strip()
    f5_label = tpl.get("transport_field_5_label") or "Field 5"
    f5_val = (getattr(inv, "extra_field_5", "") or getattr(inv, "tracking_ref", "") or getattr(inv, "order_source", "") or "").strip()
    trans_lines = [
        f"Transport Name: {xml_escape(t_name or del_mode or '-')}",
        f"Vehicle / Ref: {xml_escape((getattr(inv, 'vehicle_number', '') or getattr(inv, 'tracking_ref', '') or '-'))}",
        f"Delivery Date: {xml_escape(str(getattr(inv, 'delivery_date', '') or '-'))}",
        f"Delivery Location: {xml_escape(getattr(inv, 'delivery_location', '') or '-')}",
        f"{xml_escape(f5_label)}: {xml_escape(f5_val or del_person or '-')}",
    ]
    place_supply = f"{getattr(cust, 'state_code', '') or '32'}-{getattr(cust, 'state', '') or 'Kerala'}"
    inv_det_lines = [
        f"Invoice No. : <b>{xml_escape(inv.code)}</b>",
        f"Date : {xml_escape(str(inv.invoice_date))}",
        f"Place of supply: {xml_escape(place_supply)}",
    ]
    if inv.customer_po_ref:
        inv_det_lines.append(f"PO Ref: {xml_escape(inv.customer_po_ref)}")

    meta_grid = Table(
        [
            [
                Paragraph("Bill To", s_th),
                Paragraph("Ship To", s_th),
                Paragraph("Transportation Details", s_th),
                Paragraph("Invoice Details", s_th),
            ],
            [
                Paragraph("<br/>".join(bill_to_lines), s_td),
                Paragraph(xml_escape(ship_addr), s_td),
                Paragraph("<br/>".join(trans_lines), s_td),
                Paragraph("<br/>".join(inv_det_lines), s_td),
            ],
        ],
        colWidths=[avail * 0.28, avail * 0.24, avail * 0.26, avail * 0.22],
    )
    meta_grid.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), blue_hdr),
        ("GRID", (0, 0), (-1, -1), 0.5, _BORDER),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), pad_v),
        ("BOTTOMPADDING", (0, 0), (-1, -1), pad_v),
        ("LEFTPADDING", (0, 0), (-1, -1), pad_h),
        ("RIGHTPADDING", (0, 0), (-1, -1), pad_h),
    ]))
    story.append(meta_grid)

    # Line items table
    is_interstate = (inv.igst_amount or Decimal("0.00")) > Decimal("0.00")
    if plain_invoice:
        item_cols = [
            ("#", 0.35, "right"),
            ("Item name", 3.4, "left"),
            ("Quantity", 0.8, "right"),
            ("Unit", 0.65, "left"),
            ("Price/unit", 1.1, "right"),
            ("Amount", 1.3, "right"),
        ]
    elif is_interstate:
        item_cols = [
            ("#", 0.35, "right"),
            ("Item name", 2.4, "left"),
            ("HSN/SAC", 0.9, "left"),
            ("Quantity", 0.7, "right"),
            ("Unit", 0.6, "left"),
            ("Price/unit", 0.95, "right"),
            ("Taxable Price/unit", 1.0, "right"),
            ("Taxable amount", 1.1, "right"),
            ("IGST", 1.05, "right"),
            ("Amount", 1.15, "right"),
        ]
    else:
        item_cols = [
            ("#", 0.32, "right"),
            ("Item name", 2.1, "left"),
            ("HSN/SAC", 0.82, "left"),
            ("Quantity", 0.65, "right"),
            ("Unit", 0.55, "left"),
            ("Price/unit", 0.9, "right"),
            ("Taxable Price/unit", 0.95, "right"),
            ("Taxable amount", 1.05, "right"),
            ("CGST", 0.95, "right"),
            ("SGST", 0.95, "right"),
            ("Amount", 1.1, "right"),
        ]

    t_weight = sum(w for _, w, _ in item_cols)
    col_w = [avail * (w / t_weight) for _, w, _ in item_cols]
    it_rows: list[list[Any]] = [[Paragraph(xml_escape(h), s_th_r if al == "right" else s_th) for h, _, al in item_cols]]
    total_qty = Decimal("0.00")
    tax_by_rate: dict[Decimal, dict[str, Decimal]] = {}

    for idx, ln in enumerate(inv.lines.select_related("item", "item__uom").all(), start=1):
        iname = (getattr(getattr(ln, "item", None), "name", "") or "").strip()
        desc = (getattr(ln, "description", "") or "").strip()
        label_html = f"<b>{xml_escape(iname or desc or 'Item')}</b>" + (f"<br/><font size='{max(5, fs_sm - 0.5)}'>({xml_escape(desc)})</font>" if desc and desc != iname else "")
        hsn = getattr(getattr(ln, "item", None), "hsn_code", "") if hasattr(getattr(ln, "item", None), "hsn_code") else ""
        uom = getattr(getattr(getattr(ln, "item", None), "uom", None), "code", "") or "NOS"
        qty_val = ln.quantity or Decimal("0.00")
        total_qty += qty_val
        unit_p = ln.unit_price or Decimal("0.00")
        taxable_amt = ln.taxable_amount or Decimal("0.00")
        taxable_unit = (taxable_amt / qty_val).quantize(Decimal("0.01")) if qty_val > 0 else unit_p
        rate = ln.tax_rate or Decimal("0.00")
        cgst_v = ln.cgst_amount or Decimal("0.00")
        sgst_v = ln.sgst_amount or Decimal("0.00")
        igst_v = ln.igst_amount or Decimal("0.00")
        ltot = ln.line_total or Decimal("0.00")

        bucket = tax_by_rate.setdefault(rate, {"taxable": Decimal("0.00"), "cgst": Decimal("0.00"), "sgst": Decimal("0.00"), "igst": Decimal("0.00")})
        bucket["taxable"] += taxable_amt
        bucket["cgst"] += cgst_v
        bucket["sgst"] += sgst_v
        bucket["igst"] += igst_v

        if plain_invoice:
            row_cells = [
                Paragraph(str(idx), s_td_r),
                Paragraph(label_html, s_td),
                Paragraph(f"{qty_val:g}", s_td_r),
                Paragraph(xml_escape(uom.upper()), s_td),
                Paragraph(fmt_inr_pdf(unit_p), s_td_r),
                Paragraph(fmt_inr_pdf(ltot), s_td_r),
            ]
        elif is_interstate:
            row_cells = [
                Paragraph(str(idx), s_td_r),
                Paragraph(label_html, s_td),
                Paragraph(xml_escape(hsn or "-"), s_td),
                Paragraph(f"{qty_val:g}", s_td_r),
                Paragraph(xml_escape(uom.upper()), s_td),
                Paragraph(fmt_inr_pdf(unit_p), s_td_r),
                Paragraph(fmt_inr_pdf(taxable_unit), s_td_r),
                Paragraph(fmt_inr_pdf(taxable_amt), s_td_r),
                Paragraph(f"{fmt_inr_pdf(igst_v)}<br/>({rate:g}%)", s_td_r),
                Paragraph(fmt_inr_pdf(ltot), s_td_r),
            ]
        else:
            half_rate = rate / Decimal("2")
            row_cells = [
                Paragraph(str(idx), s_td_r),
                Paragraph(label_html, s_td),
                Paragraph(xml_escape(hsn or "-"), s_td),
                Paragraph(f"{qty_val:g}", s_td_r),
                Paragraph(xml_escape(uom.upper()), s_td),
                Paragraph(fmt_inr_pdf(unit_p), s_td_r),
                Paragraph(fmt_inr_pdf(taxable_unit), s_td_r),
                Paragraph(fmt_inr_pdf(taxable_amt), s_td_r),
                Paragraph(f"{fmt_inr_pdf(cgst_v)}<br/>({half_rate:g}%)", s_td_r),
                Paragraph(f"{fmt_inr_pdf(sgst_v)}<br/>({half_rate:g}%)", s_td_r),
                Paragraph(fmt_inr_pdf(ltot), s_td_r),
            ]
        it_rows.append(row_cells)

    taxable_tot = inv.taxable_amount or Decimal("0.00")
    cgst_tot = inv.cgst_amount or Decimal("0.00")
    sgst_tot = inv.sgst_amount or Decimal("0.00")
    igst_tot = inv.igst_amount or Decimal("0.00")
    tax_tot = inv.tax_amount or (cgst_tot + sgst_tot + igst_tot)
    grand_tot = inv.total_amount or Decimal("0.00")
    exact_sub = taxable_tot + tax_tot
    round_off = grand_tot - exact_sub

    if plain_invoice:
        it_rows.append([Paragraph("", s_td), Paragraph("<b>Total</b>", s_td_b), Paragraph(f"<b>{total_qty:g}</b>", s_td_rb), Paragraph("", s_td), Paragraph("", s_td), Paragraph(f"<b>{fmt_inr_pdf(grand_tot)}</b>", s_td_rb)])
    elif is_interstate:
        it_rows.append([Paragraph("", s_td), Paragraph("<b>Total</b>", s_td_b), Paragraph("", s_td), Paragraph(f"<b>{total_qty:g}</b>", s_td_rb), Paragraph("", s_td), Paragraph("", s_td), Paragraph("", s_td), Paragraph(f"<b>{fmt_inr_pdf(taxable_tot)}</b>", s_td_rb), Paragraph(f"<b>{fmt_inr_pdf(igst_tot)}</b>", s_td_rb), Paragraph(f"<b>{fmt_inr_pdf(grand_tot)}</b>", s_td_rb)])
    else:
        it_rows.append([Paragraph("", s_td), Paragraph("<b>Total</b>", s_td_b), Paragraph("", s_td), Paragraph(f"<b>{total_qty:g}</b>", s_td_rb), Paragraph("", s_td), Paragraph("", s_td), Paragraph("", s_td), Paragraph(f"<b>{fmt_inr_pdf(taxable_tot)}</b>", s_td_rb), Paragraph(f"<b>{fmt_inr_pdf(cgst_tot)}</b>", s_td_rb), Paragraph(f"<b>{fmt_inr_pdf(sgst_tot)}</b>", s_td_rb), Paragraph(f"<b>{fmt_inr_pdf(grand_tot)}</b>", s_td_rb)])

    items_tbl = Table(it_rows, colWidths=col_w, repeatRows=1)
    items_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), blue_hdr),
        ("BACKGROUND", (0, -1), (-1, -1), _MUTED_BG),
        ("GRID", (0, 0), (-1, -1), 0.5, _BORDER),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), pad_v),
        ("BOTTOMPADDING", (0, 0), (-1, -1), pad_v),
        ("LEFTPADDING", (0, 0), (-1, -1), pad_h),
        ("RIGHTPADDING", (0, 0), (-1, -1), pad_h),
    ]))
    story.append(items_tbl)

    # Bottom Split: Left (Tax Type breakdown + Amount in Words + Payment Mode) & Right (Amounts)
    tax_rows: list[list[Any]] = [[Paragraph("Tax type", s_th), Paragraph("Taxable amount", s_th_r), Paragraph("Rate", s_th_r), Paragraph("Tax amount", s_th_r)]]
    if not plain_invoice:
        for r_val, vals in sorted(tax_by_rate.items()):
            if is_interstate and vals["igst"] > 0:
                tax_rows.append([Paragraph("IGST", s_td), Paragraph(fmt_inr_pdf(vals["taxable"]), s_td_r), Paragraph(f"{r_val:g}%", s_td_r), Paragraph(fmt_inr_pdf(vals["igst"]), s_td_r)])
            else:
                half_r = r_val / Decimal("2")
                if vals["sgst"] > 0:
                    tax_rows.append([Paragraph("SGST", s_td), Paragraph(fmt_inr_pdf(vals["taxable"]), s_td_r), Paragraph(f"{half_r:g}%", s_td_r), Paragraph(fmt_inr_pdf(vals["sgst"]), s_td_r)])
                if vals["cgst"] > 0:
                    tax_rows.append([Paragraph("CGST", s_td), Paragraph(fmt_inr_pdf(vals["taxable"]), s_td_r), Paragraph(f"{half_r:g}%", s_td_r), Paragraph(fmt_inr_pdf(vals["cgst"]), s_td_r)])
    if len(tax_rows) == 1:
        tax_rows.append([Paragraph("Exempt / Nil", s_td), Paragraph(fmt_inr_pdf(taxable_tot), s_td_r), Paragraph("0%", s_td_r), Paragraph(fmt_inr_pdf(Decimal("0.00")), s_td_r)])

    left_w = avail * 0.54
    right_w = avail * 0.46
    tax_tbl = Table(tax_rows, colWidths=[left_w * 0.22, left_w * 0.32, left_w * 0.16, left_w * 0.30])
    tax_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), blue_hdr),
        ("GRID", (0, 0), (-1, -1), 0.5, _BORDER),
        ("TOPPADDING", (0, 0), (-1, -1), pad_v),
        ("BOTTOMPADDING", (0, 0), (-1, -1), pad_v),
        ("LEFTPADDING", (0, 0), (-1, -1), pad_h),
        ("RIGHTPADDING", (0, 0), (-1, -1), pad_h),
    ]))
    words_tbl = Table([
        [Paragraph("Invoice Amount In Words", ParagraphStyle("WT", parent=s_th, alignment=1))],
        [Paragraph(xml_escape(_inr_to_words(grand_tot)), ParagraphStyle("WV", parent=s_td, alignment=1))],
        [Paragraph("Payment mode", ParagraphStyle("PT", parent=s_th, alignment=1))],
        [Paragraph(xml_escape(getattr(inv, "payment_mode", "") or "Credit"), ParagraphStyle("PV", parent=s_td, alignment=1))],
    ], colWidths=[left_w])
    words_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, 0), blue_hdr),
        ("BACKGROUND", (0, 2), (0, 2), blue_hdr),
        ("GRID", (0, 0), (-1, -1), 0.5, _BORDER),
        ("TOPPADDING", (0, 0), (-1, -1), pad_v),
        ("BOTTOMPADDING", (0, 0), (-1, -1), pad_v),
    ]))
    left_stack = Table([[tax_tbl], [words_tbl]] if gst_registered() else [[words_tbl]], colWidths=[left_w])
    left_stack.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0)]))

    rec_amt = inv.received_amount or Decimal("0.00")
    bal_amt = inv.balance_amount or Decimal("0.00")
    show_prev = inv.show_previous_balance if show_previous_balance is None else show_previous_balance
    amt_rows: list[list[Any]] = [
        [Paragraph("Amounts", s_th), Paragraph("", s_th_r)],
        [Paragraph("Sub Total", s_td), Paragraph(fmt_inr_pdf(exact_sub), s_td_r)],
        [Paragraph("Round off", s_td), Paragraph(fmt_inr_pdf(round_off), s_td_r)],
        [Paragraph("<b>Total</b>", s_td_b), Paragraph(f"<b>{fmt_inr_pdf(grand_tot)}</b>", s_td_rb)],
        [Paragraph("Received", s_td), Paragraph(fmt_inr_pdf(rec_amt), s_td_r)],
        [Paragraph("Balance", s_td), Paragraph(fmt_inr_pdf(bal_amt), s_td_r)],
    ]
    if show_prev:
        prev_bal = inv.previous_balance_snapshot or Decimal("0.00")
        curr_bal = prev_bal + bal_amt
        amt_rows.append([Paragraph("Previous Balance", s_td), Paragraph(fmt_inr_pdf(prev_bal), s_td_r)])
        amt_rows.append([Paragraph("<b>Current Balance</b>", s_td_b), Paragraph(f"<b>{fmt_inr_pdf(curr_bal)}</b>", s_td_rb)])

    amt_tbl = Table(amt_rows, colWidths=[right_w * 0.55, right_w * 0.45])
    amt_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), blue_hdr),
        ("GRID", (0, 0), (-1, -1), 0.5, _BORDER),
        ("SPAN", (0, 0), (1, 0)),
        ("TOPPADDING", (0, 0), (-1, -1), pad_v),
        ("BOTTOMPADDING", (0, 0), (-1, -1), pad_v),
        ("LEFTPADDING", (0, 0), (-1, -1), pad_h),
        ("RIGHTPADDING", (0, 0), (-1, -1), pad_h),
    ]))
    mid_split = Table([[left_stack, amt_tbl]], colWidths=[left_w, right_w])
    mid_split.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(mid_split)

    # Footer: Bank Details + UPI QR | Terms & Conditions | Authorized Signatory (NO Acknowledgement)
    bank_lines = []
    if tpl.get("bank_name"):
        bank_lines.append(f"Name : {tpl['bank_name']}")
    if tpl.get("bank_account_number"):
        bank_lines.append(f"Account No. : {tpl['bank_account_number']}")
    if tpl.get("bank_ifsc"):
        bank_lines.append(f"IFSC code : {tpl['bank_ifsc']}")
    if not bank_lines and tpl.get("bank_details"):
        bank_lines.append(tpl["bank_details"])

    bank_text = Paragraph("<br/>".join(xml_escape(l) for l in bank_lines) or "-", s_td)
    if tpl.get("upi_id"):
        upi_uri = f"upi://pay?pa={tpl['upi_id']}&pn={tpl['name']}&am={bal_amt if bal_amt > 0 else grand_tot}&cu=INR&tn={inv.code}"
        qr_size = (14 if is_a5 else 19) * mm
        qr_widget = QrCodeWidget(upi_uri)
        b_box = qr_widget.getBounds()
        bw = max(1, b_box[2] - b_box[0])
        bh = max(1, b_box[3] - b_box[1])
        d_qr = Drawing(qr_size, qr_size, transform=[qr_size / bw, 0, 0, qr_size / bh, 0, 0])
        d_qr.add(qr_widget)
        bank_cell: Any = Table([[d_qr, bank_text], [Paragraph("<b>UPI SCAN TO PAY</b>", ParagraphStyle("UPI", parent=s_td, fontSize=5.2, textColor=blue_hdr)), ""]], colWidths=[qr_size + 3 * mm, avail * 0.36 - qr_size - 5 * mm])
        bank_cell.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 1), ("RIGHTPADDING", (0, 0), (-1, -1), 1), ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]))
    else:
        bank_cell = bank_text

    terms_text = (tpl.get("footer_note") or "Thanks for doing business with us!") + (f"\n{inv.notes}" if inv.notes else "")
    sig_label = tpl.get("authorized_signatory_label") or "Authorized Signatory"
    sig_cell = Paragraph(
        f"<font size='{fs_sm}'>For : <b>{xml_escape(tpl['name'].upper())}</b></font><br/><br/><br/><b>{xml_escape(sig_label)}</b>",
        ParagraphStyle("SigC", parent=s_td, alignment=1),
    )

    ftr_tbl = Table(
        [
            [Paragraph("Bank Details", s_th), Paragraph("Terms and Conditions", s_th), Paragraph("Signatory", s_th)],
            [bank_cell, Paragraph(xml_escape(terms_text).replace("\n", "<br/>"), s_td), sig_cell],
        ],
        colWidths=[avail * 0.36, avail * 0.34, avail * 0.30],
    )
    ftr_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), blue_hdr),
        ("GRID", (0, 0), (-1, -1), 0.5, _BORDER),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), pad_v),
        ("BOTTOMPADDING", (0, 0), (-1, -1), pad_v),
        ("LEFTPADDING", (0, 0), (-1, -1), pad_h),
        ("RIGHTPADDING", (0, 0), (-1, -1), pad_h),
    ]))
    story.append(ftr_tbl)

    _append_attached_images_to_story(story, [inv.code], avail, s_td)

    doc.build(story)
    response = HttpResponse(buf.getvalue(), content_type="application/pdf")
    return _apply_download_headers(response, filename, "pdf")


def export_tabular_response(
    fmt: str,
    *,
    title: str,
    subtitle: str = "",
    sheet_name: str = "Export",
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    filename_stem: str,
    totals: Sequence[Any] | None = None,
    company_info: dict[str, str] | None = None,
    landscape_mode: bool | None = None,
    paper_size: str = "A4",
) -> HttpResponse:
    """Unified tabular exporter for format in ('csv', 'xlsx', 'pdf')."""
    normalized = (fmt or "csv").strip().lower()
    if normalized == "csv":
        return build_csv_response(headers, rows, f"{filename_stem}.csv", totals=totals)
    if normalized in ("xlsx", "excel"):
        return build_xlsx_response(
            sheet_name, headers, rows, f"{filename_stem}.xlsx", title=title, subtitle=subtitle, totals=totals
        )
    if normalized == "pdf":
        return build_table_pdf_response(
            title,
            subtitle,
            headers,
            rows,
            f"{filename_stem}.pdf",
            totals=totals,
            company_info=company_info,
            landscape_mode=landscape_mode,
            paper_size=paper_size,
        )
    raise ValueError(f"Unsupported export format '{fmt}'. Expected csv, xlsx, or pdf.")


class TabularExportMixin:
    """
    Reusable DRF ViewSet mixin providing GET /export/?format=csv|xlsx|pdf
    over the full filtered (non-paginated) queryset. Enforces 'Export' RBAC via ACTION_MAP.
    """

    export_title: str = "Export"
    export_filename: str = "export"
    export_headers: Sequence[str] = ()
    export_landscape: bool | None = None

    def get_export_rows(self, queryset) -> list[list[Any]]:
        raise NotImplementedError

    def get_export_totals(self, queryset, rows: list[list[Any]]) -> Sequence[Any] | None:
        return None

    from rest_framework.decorators import action as _drf_action

    def perform_content_negotiation(self, request, force=False):
        if getattr(self, "action", None) in ("export", "pdf", "statement_pdf"):
            renderers = self.get_renderers()
            if renderers:
                return (renderers[0], renderers[0].media_type)
        return super().perform_content_negotiation(request, force=force)

    @_drf_action(detail=False, methods=["get"], url_path="export")
    def export(self, request):
        from rest_framework.response import Response

        fmt = (request.query_params.get("format") or "csv").strip().lower()
        paper = (request.query_params.get("paper") or "A4").strip().upper()
        qs = self.filter_queryset(self.get_queryset())
        rows = self.get_export_rows(qs)
        totals = self.get_export_totals(qs, rows)
        try:
            return export_tabular_response(
                fmt,
                title=self.export_title,
                subtitle=f"Total records: {len(rows)}",
                sheet_name=self.export_title,
                headers=self.export_headers,
                rows=rows,
                filename_stem=self.export_filename,
                totals=totals,
                landscape_mode=self.export_landscape,
                paper_size=paper,
            )
        except ValueError as exc:
            return Response({"error": {"message": str(exc)}}, status=400)

