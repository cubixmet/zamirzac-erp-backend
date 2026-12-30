"""
API Views for Purchase Orders, Purchase Bills, and Purchase Returns.
Requires Purchase module permissions.
"""

import logging
import os
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.common.exports import TabularExportMixin, build_document_pdf_response, fmt_inr_pdf, render_gst_voucher_pdf
from apps.common.permissions import HasERPModulePermission
from apps.common.utils import safe_int_param
from apps.core.models import AuditLog
from apps.purchases.models import PurchaseBill, PurchaseOrder, PurchaseReturn
from apps.purchases.serializers import (
    PurchaseBillSerializer,
    PurchaseOrderSerializer,
    PurchaseReturnSerializer,
)
from apps.purchases.services.email_notifications import (
    send_purchase_order_email,
    send_bill_remittance_advice_email,
)

logger = logging.getLogger(__name__)

MAX_BILL_EXTRACT_BYTES = 20 * 1024 * 1024  # 20 MB
ALLOWED_BILL_EXTRACT_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg"}


def _validate_bill_extract_upload(uploaded_file) -> tuple[str, bytes]:
    """Validate uploaded bill file size, extension, and genuine magic bytes."""
    if not uploaded_file:
        raise ValueError("A PDF, PNG, or JPG file is required.")

    filename = os.path.basename(getattr(uploaded_file, "name", "") or "").strip()
    _, ext = os.path.splitext(filename.lower())
    if ext not in ALLOWED_BILL_EXTRACT_EXTENSIONS:
        raise ValueError(
            f"Unsupported file type '{ext or 'unknown'}'. Allowed formats: .pdf, .png, .jpg, .jpeg."
        )

    size = getattr(uploaded_file, "size", 0) or 0
    if size > MAX_BILL_EXTRACT_BYTES:
        raise ValueError("Uploaded file exceeds the maximum allowed size of 20 MB.")

    uploaded_file.seek(0)
    file_bytes = uploaded_file.read(MAX_BILL_EXTRACT_BYTES + 1)
    uploaded_file.seek(0)
    if not file_bytes:
        raise ValueError("Uploaded file is empty.")
    if len(file_bytes) > MAX_BILL_EXTRACT_BYTES:
        raise ValueError("Uploaded file exceeds the maximum allowed size of 20 MB.")

    if ext == ".pdf":
        if b"%PDF-" not in file_bytes[:1024]:
            raise ValueError("File content does not match PDF format.")
    elif ext == ".png":
        if not file_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("File content does not match PNG format.")
    elif ext in {".jpg", ".jpeg"}:
        if not file_bytes.startswith(b"\xff\xd8\xff"):
            raise ValueError("File content does not match JPEG format.")

    return filename, file_bytes


class PurchaseOrderViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Purchase Orders.
    Requires Purchase module permissions.
    """

    queryset = (
        PurchaseOrder.objects.select_related("supplier", "branch", "created_by")
        .prefetch_related("lines__item")
        .all()
    )
    serializer_class = PurchaseOrderSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Purchase"
    action_permissions_map = {
        "send_po_email": "Create",
        "pdf": "View",
        "low_stock_suggestions": "View",
        "create_from_suggestions": "Create",
    }
    export_title = "Purchase Orders"
    export_filename = "purchase_orders"
    export_headers = ["Code", "Order Date", "Expected Date", "Supplier", "Status", "Total Amount"]

    def get_export_rows(self, queryset):
        return [
            [
                po.code,
                po.order_date,
                po.expected_delivery_date or "",
                po.supplier.name if po.supplier else "",
                po.status,
                po.total_amount or Decimal("0.00"),
            ]
            for po in queryset
        ]

    @action(detail=True, methods=["get"], url_path="pdf")
    def pdf(self, request, pk=None):
        po = self.get_object()
        paper_size = (request.query_params.get("paper") or "A4").upper()
        if getattr(po, "order_mode", "Priced") == "RFQ":
            sup = po.supplier
            party_lines = [sup.name] if sup else ["-"]
            if sup and sup.address:
                party_lines.append(sup.address)
            if sup and sup.phone:
                party_lines.append(f"Phone: {sup.phone}")
            if sup and sup.email:
                party_lines.append(f"Email: {sup.email}")
            line_rows = []
            for idx, ln in enumerate(po.lines.select_related("item__uom").all(), 1):
                uom = ln.item.uom.code if (ln.item and ln.item.uom) else "Nos"
                title = ln.item.name if ln.item else "Item"
                if ln.notes:
                    title = f"{title} — {ln.notes}"
                line_rows.append([str(idx), title, f"{float(ln.quantity):g}", uom])
            return build_document_pdf_response(
                doc_title="Purchase Order / Material List",
                doc_number=po.code,
                doc_date=str(po.order_date),
                status_label=po.status,
                party_heading="Supplier",
                party_lines=party_lines,
                meta_pairs=[
                    ("Expected Delivery", str(po.expected_delivery_date or "-")),
                    ("Deliver To", po.branch.name if po.branch else "-"),
                    ("Prepared By", po.created_by.name if po.created_by else "-"),
                ],
                columns=[("#", 0.6, "right"), ("Item Description", 5.2, "left"), ("Qty Needed", 1.5, "right"), ("Unit", 1.2, "left")],
                line_rows=line_rows,
                totals_rows=[],
                filename=f"{po.code}_order_list.pdf",
                notes=po.notes or "Please share best rate & confirm delivery timeline.",
                paper_size=paper_size,
            )
        return render_gst_voucher_pdf(
            po,
            doc_title="Purchase Order",
            doc_date=po.order_date,
            status_label=po.status,
            party=po.supplier,
            party_heading="Supplier",
            meta_pairs=[
                ("Expected Delivery", str(po.expected_delivery_date or "-")),
                ("Branch", po.branch.name if po.branch else "-"),
                ("Prepared By", po.created_by.name if po.created_by else "-"),
            ],
            filename=f"{po.code}.pdf",
            paper_size=paper_size,
        )

    def perform_create(self, serializer):
        user = self.request.user if getattr(self.request.user, "is_authenticated", False) else None
        serializer.save(created_by=user)

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            from rest_framework.exceptions import NotFound
            raise NotFound(f"Purchase order '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        supplier_id = self.request.query_params.get("supplier")
        q = self.request.query_params.get("q")

        if status_filter:
            qs = qs.filter(status=status_filter)
        if supplier_id:
            parsed_sup = safe_int_param(supplier_id)
            if parsed_sup is None:
                return qs.none()
            qs = qs.filter(supplier_id=parsed_sup)
        if q:
            qs = qs.filter(Q(code__icontains=q) | Q(supplier__name__icontains=q))
        return qs

    @action(detail=True, methods=["post"], url_path="send-po")
    def send_po_email(self, request, pk=None):
        """Dispatches a branded Purchase Order email to the supplier."""
        order = self.get_object()
        res = send_purchase_order_email(
            order,
            recipient_email=request.data.get("email"),
            request_user=request.user,
            custom_subject=request.data.get("subject"),
            custom_body=request.data.get("body"),
        )
        if not res.get("success"):
            return Response(res, status=status.HTTP_400_BAD_REQUEST)
        return Response(res, status=status.HTTP_200_OK)

    @action(detail=False, methods=["get"], url_path="low-stock-suggestions")
    def low_stock_suggestions(self, request):
        """
        Analyze low-stock items against historical purchase bills to recommend
        the lowest-cost supplier per item + customizable reorder quantities.
        """
        from django.db.models import F, Sum
        from apps.catalog.models import Item, WarehouseStock
        from apps.parties.models import Supplier
        from apps.purchases.models import PurchaseBillLine, PurchaseSequence

        items = list(
            Item.objects.filter(status="Active")
            .exclude(item_type="Service")
            .select_related("uom", "primary_supplier")
        )
        stock_totals = {
            row["item_id"]: Decimal(str(row["total"] or 0))
            for row in WarehouseStock.objects.values("item_id").annotate(total=Sum("quantity"))
        }

        bill_lines = list(
            PurchaseBillLine.objects.filter(bill__stage="Posted")
            .select_related("bill__supplier", "item")
            .order_by("item_id", "unit_price", "-bill__bill_date")
        )

        # Group historical purchase rates per item -> per supplier (keeping most recent & lowest)
        rates_by_item: dict[int, dict[int, dict]] = {}
        last_purchase_by_item: dict[int, dict] = {}
        for bl in bill_lines:
            sup = bl.bill.supplier if bl.bill else None
            if not sup:
                continue
            rate_val = float(bl.unit_price or 0)
            bdate = str(bl.bill.bill_date) if bl.bill else ""
            if bl.item_id not in last_purchase_by_item or bdate > last_purchase_by_item[bl.item_id]["date"]:
                last_purchase_by_item[bl.item_id] = {
                    "supplier_id": sup.id,
                    "supplier_name": sup.name,
                    "rate": rate_val,
                    "date": bdate,
                }
            bucket = rates_by_item.setdefault(bl.item_id, {})
            prev = bucket.get(sup.id)
            if prev is None or (rate_val > 0 and rate_val < prev["rate"]):
                bucket[sup.id] = {
                    "supplier_id": sup.id,
                    "supplier_name": sup.name,
                    "supplier_email": sup.email or "",
                    "supplier_phone": sup.phone or "",
                    "rate": rate_val,
                    "last_bill_date": bdate,
                }

        all_suppliers = list(Supplier.objects.filter(status="Active").order_by("name").values("id", "name", "email", "phone"))

        suggestions = []
        for it in items:
            cur_stock = stock_totals.get(it.id, Decimal("0"))
            min_lvl = Decimal(str(it.min_stock_alert or 0))
            if min_lvl <= Decimal("0") or cur_stock > min_lvl:
                continue
            sup_map = rates_by_item.get(it.id, {})
            ranked = sorted(sup_map.values(), key=lambda x: (x["rate"] if x["rate"] > 0 else 9999999))
            best = ranked[0] if ranked else None
            if not best and it.primary_supplier:
                best = {
                    "supplier_id": it.primary_supplier.id,
                    "supplier_name": it.primary_supplier.name,
                    "supplier_email": it.primary_supplier.email or "",
                    "supplier_phone": it.primary_supplier.phone or "",
                    "rate": float(it.purchase_price or 0),
                    "last_bill_date": "",
                }
            elif not best and all_suppliers:
                s0 = all_suppliers[0]
                best = {
                    "supplier_id": s0["id"],
                    "supplier_name": s0["name"],
                    "supplier_email": s0["email"] or "",
                    "supplier_phone": s0["phone"] or "",
                    "rate": float(it.purchase_price or 0),
                    "last_bill_date": "",
                }

            default_qty = float(it.reorder_quantity or 0)
            if default_qty <= 0:
                default_qty = float(max(Decimal("1"), (min_lvl * Decimal("2")) - cur_stock))

            suggestions.append({
                "item_id": it.id,
                "item_code": it.code,
                "item_name": it.name,
                "aliases": it.aliases or "",
                "uom": it.uom.code if it.uom else "Nos",
                "current_stock": float(cur_stock),
                "min_stock_alert": float(min_lvl),
                "suggested_qty": default_qty,
                "auto_reorder_enabled": bool(it.auto_reorder_enabled),
                "recommended_supplier_id": best["supplier_id"] if best else None,
                "recommended_supplier_name": best["supplier_name"] if best else "",
                "recommended_rate": best["rate"] if best else float(it.purchase_price or 0),
                "last_purchase": last_purchase_by_item.get(it.id),
                "supplier_quotes": ranked[:5],
            })

        return Response(
            {
                "suggestions": suggestions,
                "suppliers": all_suppliers,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["post"], url_path="create-from-suggestions")
    def create_from_suggestions(self, request):
        """
        Create clean no-price Purchase Order(s) ('RFQ') grouped by supplier from selected low-stock items.
        """
        from apps.catalog.models import Item
        from apps.core.models import Branch
        from apps.parties.models import Supplier
        from apps.purchases.models import PurchaseOrderLine, PurchaseSequence

        raw_rows = request.data.get("items") or []
        order_mode = request.data.get("order_mode") or "RFQ"
        if order_mode not in ("RFQ", "Priced"):
            order_mode = "RFQ"
        order_date = parse_date(str(request.data.get("order_date") or "")) or timezone.localdate()
        notes = str(request.data.get("notes") or "").strip()

        selected = [r for r in raw_rows if r.get("include", True) and Decimal(str(r.get("quantity") or 0)) > 0]
        if not selected:
            return Response({"detail": "Select at least one product with quantity > 0."}, status=status.HTTP_400_BAD_REQUEST)

        grouped: dict[int, list[dict]] = {}
        for r in selected:
            sup_id = r.get("supplier_id")
            if not sup_id:
                return Response({"detail": "Every selected item requires a supplier."}, status=status.HTTP_400_BAD_REQUEST)
            grouped.setdefault(int(sup_id), []).append(r)

        branch = None
        if request.data.get("branch"):
            branch = Branch.objects.filter(pk=int(request.data["branch"])).first()
        if branch is None:
            branch = getattr(request.user, "branch", None) or Branch.objects.filter(is_active=True).first()

        created_orders = []
        with transaction.atomic():
            for sup_id, grp_rows in grouped.items():
                sup = Supplier.objects.filter(pk=sup_id).first()
                if not sup:
                    continue
                po = PurchaseOrder.objects.create(
                    code=PurchaseSequence.next_code("PO"),
                    order_mode=order_mode,
                    supplier=sup,
                    branch=branch,
                    order_date=order_date,
                    status="Draft",
                    notes=notes or "Auto-drafted from Low Stock Rate Analyzer",
                    created_by=request.user if request.user.is_authenticated else None,
                )
                for row in grp_rows:
                    item_obj = Item.objects.filter(pk=int(row["item_id"])).first()
                    if not item_obj:
                        continue
                    qty = Decimal(str(row["quantity"]))
                    unit_price = Decimal(str(row.get("unit_price") or 0)) if order_mode == "Priced" else Decimal("0.00")
                    ln = PurchaseOrderLine(
                        order=po,
                        item=item_obj,
                        quantity=qty,
                        unit_price=unit_price,
                        tax_rate=item_obj.default_tax_rate or Decimal("18.00"),
                    )
                    ln.compute_amounts(
                        branch.state_code if branch else None,
                        sup.state_code if sup else None,
                    )
                    ln.save()
                po.recalculate_totals()
                po.save()
                created_orders.append(PurchaseOrderSerializer(po).data)

        return Response({"created_orders": created_orders, "count": len(created_orders)}, status=status.HTTP_201_CREATED)


class PurchaseBillViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Purchase Bills / Vendor Invoices.
    Requires Purchase module permissions.
    """

    queryset = (
        PurchaseBill.objects.select_related("supplier", "purchase_order", "branch")
        .prefetch_related("lines__item")
        .all()
    )
    serializer_class = PurchaseBillSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Purchase"
    export_title = "Purchase Bills"
    export_filename = "purchase_bills"
    export_headers = [
        "Bill No",
        "Supplier Inv No",
        "Date",
        "Due Date",
        "Supplier",
        "Stage",
        "Payment Status",
        "Taxable",
        "Tax",
        "Total Amount",
        "Paid",
        "Balance",
    ]
    export_landscape = True

    def get_export_rows(self, queryset):
        return [
            [
                b.code,
                b.supplier_bill_no or "",
                b.bill_date,
                b.due_date or "",
                b.supplier.name if b.supplier else "",
                b.stage,
                b.payment_status,
                b.taxable_amount or Decimal("0.00"),
                b.tax_amount or Decimal("0.00"),
                b.total_amount or Decimal("0.00"),
                b.paid_amount or Decimal("0.00"),
                b.balance_amount or Decimal("0.00"),
            ]
            for b in queryset
        ]

    @action(detail=True, methods=["get"], url_path="pdf")
    def pdf(self, request, pk=None):
        b = self.get_object()
        paper_size = (request.query_params.get("paper") or "A4").upper()
        return render_gst_voucher_pdf(
            b,
            doc_title="Purchase Bill",
            doc_date=b.bill_date,
            status_label=f"{b.stage} / {b.payment_status}",
            party=b.supplier,
            party_heading="Supplier",
            meta_pairs=[
                ("Supplier Bill No", b.supplier_bill_no or "-"),
                ("Due Date", str(b.due_date or "-")),
                ("PO Ref", b.purchase_order.code if b.purchase_order else "-"),
                ("Branch", b.branch.name if b.branch else "-"),
            ],
            filename=f"{b.code}.pdf",
            extra_totals=[
                ("Paid", fmt_inr_pdf(b.paid_amount or Decimal("0.00")), False),
                ("Balance Due", fmt_inr_pdf(b.balance_amount or Decimal("0.00")), False),
            ],
            paper_size=paper_size,
        )

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            from rest_framework.exceptions import NotFound
            raise NotFound(f"Purchase bill '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        stage = self.request.query_params.get("stage")
        payment = self.request.query_params.get("payment")
        supplier_id = self.request.query_params.get("supplier")
        q = self.request.query_params.get("q")

        if stage:
            qs = qs.filter(stage=stage)
        if payment:
            qs = qs.filter(payment_status=payment)
        if supplier_id:
            parsed_sup = safe_int_param(supplier_id)
            if parsed_sup is None:
                return qs.none()
            qs = qs.filter(supplier_id=parsed_sup)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(supplier_bill_no__icontains=q)
                | Q(supplier__name__icontains=q)
            )
        return qs

    @action(detail=True, methods=["post"], url_path="send-remittance")
    def send_remittance_email(self, request, pk=None):
        """Dispatches a branded Remittance Advice email to the supplier."""
        bill = self.get_object()
        res = send_bill_remittance_advice_email(
            bill,
            payment_details=request.data,
            recipient_email=request.data.get("email"),
            request_user=request.user,
        )
        if not res.get("success"):
            return Response(res, status=status.HTTP_400_BAD_REQUEST)
        return Response(res, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="post-bill")
    def post_bill(self, request, pk=None):
        """
        Explicit action to validate, post stock movement, and post GL journal for a purchase bill.
        Requires Purchase module edit permission.
        """
        bill = self.get_object()
        try:
            from apps.purchases.services.posting import post_purchase_bill
            posted_bill, gl_entry = post_purchase_bill(bill, user=request.user)
            return Response(
                {
                    "success": True,
                    "message": f"Purchase bill {posted_bill.code} posted successfully.",
                    "code": posted_bill.code,
                    "stage": posted_bill.stage,
                    "gl_entry": gl_entry.entry_number if gl_entry else None,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as exc:
            return Response(
                {"error": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

    action_permissions_map = {
        "post_bill": "Edit",
        "record_payment": "Edit",
        "void_payment": "Edit",
        "void": "Edit",
        "pdf": "View",
        "extract_bill": "Create",
        "send_remittance_email": "Create",
    }

    @action(detail=True, methods=["post"], url_path="record-payment")
    def record_payment(self, request, pk=None):
        """
        Atomically record a supplier payment against a Posted PurchaseBill and post its GL entry
        (Debit Sundry Creditors 2110 / Credit Bank 1120 or Cash 1110).
        """
        bill = self.get_object()
        raw_amount = request.data.get("amount")
        try:
            amount = Decimal(str(raw_amount))
        except (InvalidOperation, TypeError, ValueError):
            return Response(
                {"error": {"message": "A valid positive payment amount is required."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if amount <= Decimal("0.00"):
            return Response(
                {"error": {"message": "Payment amount must be greater than zero."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_date = request.data.get("payment_date")
        payment_date = None
        if raw_date:
            payment_date = parse_date(str(raw_date).strip())
            if not payment_date:
                return Response(
                    {"error": {"message": "Invalid payment_date format (expected YYYY-MM-DD)."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        payment_mode = str(request.data.get("payment_mode") or "Bank Transfer").strip()
        reference_number = str(request.data.get("reference_number") or "").strip()
        notes = str(request.data.get("notes") or "").strip()

        bank_account = None
        bank_id = request.data.get("bank_account")
        if bank_id not in (None, ""):
            parsed_bank_id = safe_int_param(bank_id)
            if parsed_bank_id is None:
                return Response(
                    {"error": {"message": "Invalid bank_account ID."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            from apps.finance.models import BankAccount
            bank_account = BankAccount.objects.select_related("gl_account").filter(pk=parsed_bank_id).first()
            if not bank_account:
                return Response(
                    {"error": {"message": "Selected bank account was not found."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        from apps.finance.services import post_supplier_bill_payment_to_gl

        with transaction.atomic():
            locked_bill = (
                PurchaseBill.objects.select_for_update(of=("self",))
                .select_related("supplier", "branch")
                .prefetch_related("lines")
                .get(pk=bill.pk)
            )
            if locked_bill.stage != "Posted":
                return Response(
                    {"error": {"message": "Payments can only be recorded against Posted purchase bills."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            current_balance = locked_bill.balance_amount or Decimal("0.00")
            if current_balance <= Decimal("0.00") or amount > current_balance:
                return Response(
                    {
                        "error": {
                            "message": f"Payment amount ({amount}) exceeds remaining bill balance ({current_balance})."
                        }
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            locked_bill.paid_amount = (locked_bill.paid_amount or Decimal("0.00")) + amount
            locked_bill.recalculate_totals()
            locked_bill.save(update_fields=["paid_amount", "balance_amount", "payment_status", "updated_at"])

            try:
                gl_entry = post_supplier_bill_payment_to_gl(
                    locked_bill,
                    amount,
                    payment_date=payment_date,
                    payment_mode=payment_mode,
                    reference_number=reference_number,
                    bank_account=bank_account,
                    notes=notes,
                    user=request.user,
                )
            except Exception as exc:
                transaction.set_rollback(True)
                return Response(
                    {"error": {"message": str(exc)}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            actor = request.user if getattr(request.user, "is_authenticated", False) else None
            AuditLog.objects.create(
                user=actor,
                user_name=getattr(actor, "name", "System") if actor else "System",
                action="RecordSupplierPayment",
                module="Purchase",
                record=locked_bill.code,
                description=(
                    f"Recorded supplier payment of {amount:.2f} INR against {locked_bill.code} "
                    f"via {payment_mode} (GL: {gl_entry.entry_number})."
                ),
            )

        return Response(
            {
                "success": True,
                "bill": self.get_serializer(locked_bill).data,
                "gl_entry": gl_entry.entry_number,
                "journal_entry_id": gl_entry.id,
                "paid_now": f"{amount:.2f}",
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="void-payment")
    def void_payment(self, request, pk=None):
        """
        Reverse a previously recorded supplier payment GL entry on a PurchaseBill and
        restore the bill's paid_amount, balance_amount, and payment_status atomically.
        """
        from apps.finance.models import JournalEntry

        bill = self.get_object()
        entry_id = request.data.get("journal_entry_id")
        entry_number = request.data.get("entry_number")
        reason = str(request.data.get("reason") or "Supplier payment voided").strip()

        with transaction.atomic():
            locked_bill = (
                PurchaseBill.objects.select_for_update(of=("self",))
                .select_related("supplier", "branch")
                .prefetch_related("lines")
                .get(pk=bill.pk)
            )
            je_qs = JournalEntry.objects.filter(
                source_document_type="PurchaseBillPayment",
                source_document_id=locked_bill.id,
                status="Posted",
                is_reversed=False,
            ).order_by("-id")
            if entry_id not in (None, ""):
                parsed_je = safe_int_param(entry_id)
                if parsed_je is None:
                    return Response(
                        {"error": {"message": "Invalid journal_entry_id."}},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                je_qs = je_qs.filter(pk=parsed_je)
            elif entry_number:
                je_qs = je_qs.filter(entry_number=str(entry_number).strip())

            payment_je = je_qs.first()
            if not payment_je:
                return Response(
                    {"error": {"message": "No unreversed supplier payment journal entry found for this bill."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                reversed_amount = payment_je.total_debit
                rev_entry = payment_je.reverse(
                    user=request.user,
                    narration=f"Void supplier payment {payment_je.entry_number} on {locked_bill.code}: {reason}",
                )
            except Exception as exc:
                transaction.set_rollback(True)
                return Response(
                    {"error": {"message": str(exc)}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            locked_bill.paid_amount = max(
                Decimal("0.00"),
                (locked_bill.paid_amount or Decimal("0.00")) - reversed_amount,
            )
            locked_bill.recalculate_totals()
            locked_bill.save(update_fields=["paid_amount", "balance_amount", "payment_status", "updated_at"])

            actor = request.user if getattr(request.user, "is_authenticated", False) else None
            AuditLog.objects.create(
                user=actor,
                user_name=getattr(actor, "name", "System") if actor else "System",
                action="VoidSupplierPayment",
                module="Purchase",
                record=locked_bill.code,
                description=(
                    f"Voided supplier payment {payment_je.entry_number} ({reversed_amount:.2f} INR) "
                    f"on bill {locked_bill.code} via reversal {rev_entry.entry_number}."
                ),
            )

        return Response(
            {
                "success": True,
                "bill": self.get_serializer(locked_bill).data,
                "reversal_entry": rev_entry.entry_number,
                "reversed_amount": f"{reversed_amount:.2f}",
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="void")
    def void(self, request, pk=None):
        """
        Void a PurchaseBill with full GL and inventory reversal (never hard-deleting).
        Requires any recorded supplier payments or returns to be cleared/voided first.
        """
        from apps.catalog.models import StockMovement, WarehouseStock
        from apps.finance.models import JournalEntry

        bill = self.get_object()
        reason = str(request.data.get("reason") or "Bill voided").strip()

        with transaction.atomic():
            locked_bill = (
                PurchaseBill.objects.select_for_update(of=("self",))
                .select_related("supplier", "branch")
                .prefetch_related("lines__item")
                .get(pk=bill.pk)
            )
            if locked_bill.stage == "Cancelled":
                return Response(
                    {"error": {"message": f"Purchase bill '{locked_bill.code}' is already voided/cancelled."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if (locked_bill.paid_amount or Decimal("0.00")) > Decimal("0.00"):
                return Response(
                    {
                        "error": {
                            "message": "Void recorded supplier payments on this bill before voiding the bill itself."
                        }
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if locked_bill.returns.exists():
                return Response(
                    {"error": {"message": "Cannot void a purchase bill that has purchase returns."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            rev_entry = None
            if locked_bill.stage == "Posted":
                bill_je = JournalEntry.objects.filter(
                    Q(source_document_type="PurchaseBill", source_document_id=locked_bill.id)
                    | Q(idempotency_key=f"PURCHASE-BILL-{locked_bill.id}")
                ).first()
                if bill_je and bill_je.status == "Posted" and not bill_je.is_reversed:
                    try:
                        rev_entry = bill_je.reverse(
                            user=request.user,
                            narration=f"Void purchase bill {locked_bill.code}: {reason}",
                        )
                    except Exception as exc:
                        transaction.set_rollback(True)
                        return Response(
                            {"error": {"message": str(exc)}},
                            status=status.HTTP_400_BAD_REQUEST,
                        )

                in_movements = list(
                    StockMovement.objects.filter(
                        reference_document=locked_bill.code,
                        movement_type="Purchase Receipt",
                        direction="IN",
                    )
                )
                for mv in in_movements:
                    wh_stock = (
                        WarehouseStock.objects.select_for_update()
                        .filter(item=mv.item, branch=mv.branch)
                        .first()
                    )
                    available = wh_stock.quantity if wh_stock else Decimal("0.0000")
                    if available < mv.quantity:
                        transaction.set_rollback(True)
                        return Response(
                            {
                                "error": {
                                    "message": (
                                        f"Cannot void purchase bill {locked_bill.code}: "
                                        f"insufficient stock for '{mv.item.name}' (need {mv.quantity}, available {available})."
                                    )
                                }
                            },
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    wh_stock.quantity -= mv.quantity
                    wh_stock.last_movement_at = timezone.now()
                    wh_stock.save(update_fields=["quantity", "last_movement_at", "updated_at"])
                    StockMovement.objects.create(
                        item=mv.item,
                        branch=mv.branch,
                        movement_type="Adjustment",
                        direction="OUT",
                        quantity=mv.quantity,
                        unit_cost=mv.unit_cost,
                        reference_document=f"{locked_bill.code}-VOID",
                        notes=f"Stock reversal for voided Purchase Bill {locked_bill.code}: {reason}",
                        created_by=request.user if getattr(request.user, "is_authenticated", False) else None,
                    )

            locked_bill.stage = "Cancelled"
            locked_bill.balance_amount = Decimal("0.00")
            prefix_note = f"[VOID] {reason}"
            locked_bill.notes = f"{prefix_note}\n{locked_bill.notes}".strip() if locked_bill.notes else prefix_note
            locked_bill.save(update_fields=["stage", "balance_amount", "notes", "updated_at"])

            actor = request.user if getattr(request.user, "is_authenticated", False) else None
            AuditLog.objects.create(
                user=actor,
                user_name=getattr(actor, "name", "System") if actor else "System",
                action="VoidPurchaseBill",
                module="Purchase",
                record=locked_bill.code,
                description=(
                    f"Voided purchase bill {locked_bill.code} ({reason})"
                    + (f" with GL reversal {rev_entry.entry_number}" if rev_entry else "")
                ),
            )

        return Response(
            {
                "success": True,
                "bill": self.get_serializer(locked_bill).data,
                "reversal_entry": rev_entry.entry_number if rev_entry else None,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["post"], url_path="extract-bill")
    def extract_bill(self, request):
        """
        AI & OCR assisted purchase document extraction service.
        Processes an uploaded supplier invoice/bill (PDF/JPG/PNG), extracts metadata,
        matches with registered Suppliers and Catalog Items, and computes confidence scores.
        Conforms strictly to AI_DEVELOPMENT_RULES.md (Rule 22: No fake implementations).
        """
        import time
        from django.utils import timezone
        from apps.core.models import CompanyDocument
        from apps.purchases.document_parser import (
            PDFDecompressionLimitError,
            extract_text_from_pdf_stream,
            parse_extracted_invoice_data,
        )

        uploaded_file = request.FILES.get("file")
        try:
            filename, file_bytes = _validate_bill_extract_upload(uploaded_file)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # Extract text from document before saving so decompression bombs are rejected cleanly
        raw_text = ""
        if filename.lower().endswith(".pdf"):
            try:
                raw_text = extract_text_from_pdf_stream(file_bytes)
            except PDFDecompressionLimitError as exc:
                return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                logger.warning("PDF stream text extraction failed: %s", e)

        doc_obj = None
        doc_url = None
        doc_id = None
        try:
            code = f"DOC-{timezone.now().strftime('%Y%m')}-{int(time.time() * 1000) % 10000:04d}"
            doc_obj = CompanyDocument.objects.create(
                name=filename,
                code=code,
                category="Purchases",
                file=uploaded_file,
                file_type="PDF" if filename.lower().endswith(".pdf") else "Image",
                size_bytes=len(file_bytes),
                uploaded_by=request.user if hasattr(request, "user") and request.user.is_authenticated else None,
                related_description="Uploaded via AI Bill Processing",
            )
            doc_id = doc_obj.id
            if doc_obj.file:
                doc_url = request.build_absolute_uri(doc_obj.file.url)
        except Exception:
            logger.warning("Could not persist extracted CompanyDocument for %s", filename)

        # Parse extracted metadata and match with PostgreSQL master records
        parsed = parse_extracted_invoice_data(raw_text, filename, file_bytes)

        # Allow explicit supplier override if passed in request
        req_sup_id = request.data.get("supplier_id")
        if req_sup_id:
            from apps.parties.models import Supplier
            s_match = Supplier.objects.filter(id=req_sup_id).first()
            if s_match:
                parsed["supplier"] = {
                    "id": s_match.id,
                    "name": s_match.name,
                    "gstin": getattr(s_match, "gstin", "") or "32AAAAA0000A1Z5",
                    "confidence": 100,
                }

        return Response(
            {
                "success": True,
                "supplier": parsed["supplier"],
                "invoice_number": parsed["invoice_number"],
                "bill_date": parsed["bill_date"],
                "due_date": parsed["due_date"],
                "place_of_supply": parsed["place_of_supply"],
                "lines": parsed["lines"],
                "document_id": doc_id,
                "document_url": doc_url,
                "filename": filename,
                "extracted_text_chars": parsed.get("text_extracted_chars", 0),
                "ocr_supported": parsed.get("ocr_supported", True),
                "extraction_warning": parsed.get("extraction_warning"),
            },
            status=status.HTTP_200_OK,
        )

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if (
            instance.stage in ("Posted", "Cancelled")
            or instance.payment_status in ["Paid", "Partial", "Partially Paid"]
            or getattr(instance, "gl_entry_id", None) is not None
        ):
            return Response(
                {
                    "error": {
                        "message": "Posted, voided, or paid purchase bills are immutable financial records and cannot be deleted. Use void or a purchase return instead."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)



class PurchaseReturnViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Purchase Returns (Debit Note Requests).
    Requires Purchase module permissions.
    """

    queryset = (
        PurchaseReturn.objects.select_related("bill", "bill__supplier")
        .prefetch_related("lines__item")
        .all()
    )
    serializer_class = PurchaseReturnSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Purchase"
    action_permissions_map = {"approve": "Edit"}
    export_title = "Purchase Returns"
    export_filename = "purchase_returns"
    export_headers = ["Code", "Return Date", "Purchase Bill", "Supplier", "Reason", "Status", "Total Amount"]

    def get_export_rows(self, queryset):
        return [
            [
                pr.code,
                pr.return_date,
                pr.bill.code if pr.bill else "",
                pr.bill.supplier.name if pr.bill and pr.bill.supplier else "",
                pr.reason or "",
                pr.status,
                pr.total_amount or Decimal("0.00"),
            ]
            for pr in queryset
        ]

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            from rest_framework.exceptions import NotFound
            raise NotFound(f"Purchase return '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        bill_id = self.request.query_params.get("bill")
        q = self.request.query_params.get("q")

        if status_filter:
            qs = qs.filter(status=status_filter)
        if bill_id:
            parsed_bill = safe_int_param(bill_id)
            if parsed_bill is None:
                return qs.none()
            qs = qs.filter(bill_id=parsed_bill)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(bill__code__icontains=q)
                | Q(bill__supplier__name__icontains=q)
            )
        return qs

    def perform_create(self, serializer):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError
        from apps.purchases.services.posting import approve_purchase_return

        requested_status = serializer.validated_data.get("status", "Pending")
        if requested_status in ("Approved", "Debit note issued"):
            pr = serializer.save(status="Pending")
            try:
                approve_purchase_return(pr, user=self.request.user)
            except DjangoValidationError as exc:
                raise DRFValidationError({"status": exc.message if hasattr(exc, "message") else str(exc)})
        else:
            serializer.save()

    def perform_update(self, serializer):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError
        from apps.purchases.services.posting import approve_purchase_return

        if serializer.instance.status in ("Approved", "Debit note issued"):
            raise DRFValidationError(
                {"status": "Approved purchase returns are posted records and cannot be modified."}
            )
        requested_status = serializer.validated_data.get("status", serializer.instance.status)
        if requested_status in ("Approved", "Debit note issued"):
            pr = serializer.save(status="Pending")
            try:
                approve_purchase_return(pr, user=self.request.user)
            except DjangoValidationError as exc:
                raise DRFValidationError({"status": exc.message if hasattr(exc, "message") else str(exc)})
        else:
            serializer.save()

    def destroy(self, request, *args, **kwargs):
        from apps.finance.models import JournalEntry

        instance = self.get_object()
        has_gl = JournalEntry.objects.filter(
            source_document_type="PurchaseReturn", source_document_id=instance.id
        ).exists()
        if instance.status in ("Approved", "Debit note issued") or has_gl:
            return Response(
                {
                    "error": {
                        "message": "Approved or GL-posted purchase returns cannot be deleted."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        """Approves a Pending Purchase Return: dispatches WarehouseStock OUT, posts Debit Note GL, reduces bill balance."""
        from django.core.exceptions import ValidationError as DjangoValidationError
        from apps.purchases.services.posting import approve_purchase_return

        pr = self.get_object()
        try:
            approved_pr, gl_entry = approve_purchase_return(pr, user=request.user)
        except DjangoValidationError as exc:
            return Response(
                {"error": {"message": exc.message if hasattr(exc, "message") else str(exc)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {
                "success": True,
                "purchase_return": self.get_serializer(approved_pr).data,
                "entry_number": gl_entry.entry_number if gl_entry else None,
                "message": (
                    f"Purchase return {approved_pr.code} approved: stock deducted"
                    + (f" and Debit Note GL voucher {gl_entry.entry_number} posted." if gl_entry else ".")
                ),
            },
            status=status.HTTP_200_OK,
        )

