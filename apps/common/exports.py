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
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from apps.common.utils import sanitize_csv_cell, sanitize_csv_filename

_NAVY = colors.HexColor("#13213F")
_SLATE = colors.HexColor("#475569")
_MUTED_BG = colors.HexColor("#F8FAFC")
_ALT_ROW = colors.HexColor("#F1F5F9")
_BORDER = colors.HexColor("#CBD5E1")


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
        "gstin": company.gstin or "",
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
) -> HttpResponse:
    """Render an A4 tabular report/export PDF via ReportLab."""
    meta = company_info or get_company_export_meta()
    use_landscape = landscape_mode if landscape_mode is not None else len(headers) > 6
    pagesize = landscape(A4) if use_landscape else A4

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=pagesize,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=14 * mm,
        bottomMargin=16 * mm,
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
) -> HttpResponse:
    """
    Render a standardized A4 business voucher PDF (Invoice, Quotation, PO, Bill, Receipt, etc.).
    columns: list of (header_text, relative_width_weight, align['left'|'right'])
    totals_rows: list of (label, formatted_value, is_grand_total)
    """
    meta = company_info or get_company_export_meta()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=14 * mm,
        bottomMargin=18 * mm,
        title=f"{doc_title} {doc_number}",
    )
    avail = A4[0] - doc.leftMargin - doc.rightMargin
    styles = getSampleStyleSheet()

    h_co = ParagraphStyle("DocCo", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=14, textColor=_NAVY, leading=17)
    h_doc = ParagraphStyle("DocType", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=15, textColor=_NAVY, alignment=2, leading=18)
    s_small = ParagraphStyle("DocSmall", parent=styles["Normal"], fontName="Helvetica", fontSize=8.5, textColor=_SLATE, leading=11)
    s_small_r = ParagraphStyle("DocSmallR", parent=s_small, alignment=2)
    s_lbl = ParagraphStyle("DocLbl", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8, textColor=_SLATE, leading=10)
    s_val = ParagraphStyle("DocVal", parent=styles["Normal"], fontName="Helvetica", fontSize=9, textColor=colors.HexColor("#0F172A"), leading=12)
    s_val_b = ParagraphStyle("DocValB", parent=s_val, fontName="Helvetica-Bold")
    s_th = ParagraphStyle("DocTh", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8.5, textColor=colors.white, leading=11)
    s_th_r = ParagraphStyle("DocThR", parent=s_th, alignment=2)
    s_td = ParagraphStyle("DocTd", parent=styles["Normal"], fontName="Helvetica", fontSize=8.5, textColor=colors.HexColor("#0F172A"), leading=11)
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

    taxable = getattr(doc_obj, "taxable_amount", None) or Decimal("0.00")
    cgst = getattr(doc_obj, "cgst_amount", None) or Decimal("0.00")
    sgst = getattr(doc_obj, "sgst_amount", None) or Decimal("0.00")
    igst = getattr(doc_obj, "igst_amount", None) or Decimal("0.00")
    tax_amt = getattr(doc_obj, "tax_amount", None) or (cgst + sgst + igst)
    total = getattr(doc_obj, "total_amount", None) or Decimal("0.00")

    totals_rows: list[tuple[str, str, bool]] = [("Taxable Value", fmt_inr_pdf(taxable), False)]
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
    )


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
            )
        except ValueError as exc:
            return Response({"error": {"message": str(exc)}}, status=400)

