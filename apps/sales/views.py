"""
API views for Quotations, Sales Orders, Sales Invoices, and Sales Returns.
Requires appropriate Quotations or Sales module permissions.
"""

from decimal import Decimal
import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from django.core.exceptions import ValidationError as DjangoValidationError

from apps.common.exports import (
    TabularExportMixin,
    build_document_pdf_response,
    export_tabular_response,
    fmt_inr_pdf,
    render_gst_voucher_pdf,
)
from apps.common.gst import sales_invoice_title
from apps.common.permissions import HasERPModulePermission
from apps.common.utils import safe_int_param
from apps.core.models import AuditLog
from apps.finance.models import JournalEntry
from apps.finance.services import (
    post_customer_payment_to_gl,
    post_sales_invoice_to_gl,
)
from apps.sales.services.email_notifications import (
    send_batch_payment_reminders,
    send_customer_payment_receipt_email,
    send_payment_reminder_email,
    send_quotation_email,
    send_sales_invoice_email,
)

logger = logging.getLogger(__name__)
from apps.sales.tasks import async_send_sales_invoice_email
from apps.sales.services.order_fulfillment import (
    approve_sales_return,
    convert_sales_order_to_invoice,
    dispatch_sales_invoice_stock,
    post_or_adjust_credit_note,
    reverse_sales_invoice_stock,
)
from apps.sales.models import (
    CreditNote,
    CustomerPayment,
    Lead,
    Quotation,
    QuotationTemplate,
    SalesAttachment,
    SalesFollowUp,
    SalesInvoice,
    SalesInvoiceLine,
    SalesOrder,
    SalesOrderLine,
    SalesReturn,
    SalesSequence,
)
from apps.sales.serializers import (
    CreditNoteSerializer,
    CustomerPaymentSerializer,
    LeadSerializer,
    QuotationSerializer,
    QuotationTemplateSerializer,
    SalesAttachmentSerializer,
    SalesFollowUpSerializer,
    SalesInvoiceSerializer,
    SalesOrderSerializer,
    SalesReturnSerializer,
)


class QuotationViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Quotations.
    Requires Quotations module permissions.
    """

    queryset = (
        Quotation.objects.select_related("customer", "branch", "assigned_owner")
        .prefetch_related("lines__item")
        .all()
    )
    serializer_class = QuotationSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Quotations"
    action_permissions_map = {
        "pdf": "View",
        "price_history": "View",
        "send_email": "Edit",
        "convert_to_invoice": "Create",
        "convert_to_order": "Create",
    }
    export_title = "Quotations"
    export_filename = "quotations"
    export_headers = ["Code", "Date", "Valid Until", "Customer", "Status", "Taxable", "Tax", "Total Amount"]

    def get_export_rows(self, queryset):
        return [
            [
                q.code,
                q.quotation_date,
                q.valid_till or "",
                q.customer.name if q.customer else "",
                q.status,
                q.taxable_amount or Decimal("0.00"),
                q.tax_amount or Decimal("0.00"),
                q.total_amount or Decimal("0.00"),
            ]
            for q in queryset
        ]

    @action(detail=True, methods=["get"], url_path="pdf")
    def pdf(self, request, pk=None):
        q = self.get_object()
        paper = (request.query_params.get("paper") or "A4").upper()
        return render_gst_voucher_pdf(
            q,
            doc_title="Quotation",
            doc_date=q.quotation_date,
            status_label=q.status,
            party=q.customer,
            party_heading="Quotation For",
            meta_pairs=[
                ("Valid Until", str(q.valid_till or "-")),
                ("Branch", q.branch.name if q.branch else "-"),
                ("Prepared By", q.assigned_owner.name if q.assigned_owner else "-"),
            ],
            filename=f"{q.code}.pdf",
            paper_size=paper,
        )

    @action(detail=False, methods=["get"], url_path="price-history")
    def price_history(self, request):
        """
        Returns historical quoted (and optionally invoiced) unit prices per customer & item
        so staff can see what rate was quoted previously.
        """
        from apps.sales.models import QuotationLine

        qs = QuotationLine.objects.select_related(
            "quotation", "quotation__customer", "item", "item__uom"
        ).order_by("-quotation__quotation_date", "-id")

        customer_id = request.query_params.get("customer")
        item_id = request.query_params.get("item")
        q_search = (request.query_params.get("q") or "").strip()

        if customer_id and str(customer_id) != "all":
            parsed_cust = safe_int_param(customer_id)
            if parsed_cust is not None:
                qs = qs.filter(quotation__customer_id=parsed_cust)
        if item_id and str(item_id) != "all":
            parsed_item = safe_int_param(item_id)
            if parsed_item is not None:
                qs = qs.filter(item_id=parsed_item)
            else:
                qs = qs.filter(item__code__iexact=item_id)
        if q_search:
            qs = qs.filter(
                Q(quotation__code__icontains=q_search)
                | Q(quotation__customer__name__icontains=q_search)
                | Q(item__name__icontains=q_search)
                | Q(item__code__icontains=q_search)
                | Q(description__icontains=q_search)
            )

        rows = []
        for ln in qs[:150]:
            q_obj = ln.quotation
            rows.append({
                "id": ln.id,
                "quotation_id": q_obj.id,
                "quotation_code": q_obj.code,
                "quotation_date": str(q_obj.quotation_date),
                "status": q_obj.status,
                "customer_id": q_obj.customer_id,
                "customer_name": q_obj.customer.name if q_obj.customer else "",
                "item_id": ln.item_id,
                "item_code": ln.item.code if ln.item else "",
                "item_name": (ln.item.name if ln.item else "") or ln.description,
                "uom": ln.item.uom.code if (ln.item and ln.item.uom) else "Nos",
                "quantity": float(ln.quantity or 0),
                "unit_price": float(ln.unit_price or 0),
                "discount_percentage": float(ln.discount_percentage or 0),
                "net_unit_price": round(
                    float(ln.unit_price or 0) * (1 - float(ln.discount_percentage or 0) / 100.0), 2
                ),
                "tax_rate": float(ln.tax_rate or 0),
                "line_total": float(ln.line_total or 0),
            })
        return Response({"results": rows}, status=status.HTTP_200_OK)

    def get_queryset(self):
        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        customer_id = self.request.query_params.get("customer")
        q = self.request.query_params.get("q")

        if status_filter:
            qs = qs.filter(status=status_filter)
        if customer_id:
            parsed_cust = safe_int_param(customer_id)
            if parsed_cust is None:
                return qs.none()
            qs = qs.filter(customer_id=parsed_cust)
        if q:
            qs = qs.filter(Q(code__icontains=q) | Q(customer__name__icontains=q))
        return qs

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            from rest_framework.exceptions import NotFound
            raise NotFound(f"Quotation '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    @action(detail=True, methods=["post"], url_path="convert")
    def convert_to_invoice(self, request, pk=None):
        """
        Converts an accepted/active quotation into a sales invoice.
        Enforces that quotation cannot be converted twice or converted from invalid states.
        """
        target = self.get_object()

        with transaction.atomic():
            quotation = (
                Quotation.objects.select_for_update(of=("self",))
                .select_related("customer", "branch", "assigned_owner")
                .prefetch_related("lines__item")
                .get(pk=target.pk)
            )

            if quotation.status == "Converted":
                return Response(
                    {
                        "success": False,
                        "error": {
                            "code": "ALREADY_CONVERTED",
                            "message": f"Quotation {quotation.code} has already been converted to invoice {quotation.converted_to}.",
                        },
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if quotation.status in ["Rejected", "Expired"]:
                return Response(
                    {
                        "success": False,
                        "error": {
                            "code": "INVALID_STATE",
                            "message": f"Cannot convert quotation in '{quotation.status}' state.",
                        },
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            branch_state = quotation.branch.state_code if quotation.branch else None
            customer_state = quotation.customer.state_code
            payload = request.data if isinstance(request.data, dict) else {}

            inv_code = SalesSequence.next_code("INV")
            from django.db.models import Sum

            prev_bal = (
                SalesInvoice.objects.filter(
                    customer=quotation.customer,
                    is_non_gst=False,
                    balance_amount__gt=Decimal("0.00"),
                ).aggregate(total=Sum("balance_amount"))["total"]
                or Decimal("0.00")
            )
            invoice = SalesInvoice.objects.create(
                code=inv_code,
                customer=quotation.customer,
                branch=quotation.branch,
                quotation=quotation,
                invoice_date=payload.get("invoice_date") or timezone.now().date(),
                due_date=payload.get("due_date") or None,
                status="Pending",
                salesperson=quotation.assigned_owner,
                order_source=payload.get("order_source", "Quotation"),
                delivery_mode=payload.get("delivery_mode", ""),
                transport_name=payload.get("transport_name", ""),
                vehicle_number=payload.get("vehicle_number", ""),
                delivery_person=payload.get("delivery_person", ""),
                delivery_person_phone=payload.get("delivery_person_phone", ""),
                delivery_location=payload.get("delivery_location", ""),
                tracking_ref=payload.get("tracking_ref", ""),
                ship_to_address=payload.get("ship_to_address", ""),
                payment_mode=payload.get("payment_mode", "Credit"),
                extra_field_5=payload.get("extra_field_5", ""),
                show_previous_balance=payload.get("show_previous_balance", True),
                previous_balance_snapshot=prev_bal,
                notes=payload.get("notes") or f"Converted from quotation {quotation.code}. {quotation.notes}".strip(),
            )

            custom_lines = payload.get("lines")
            if isinstance(custom_lines, list) and len(custom_lines) > 0:
                from apps.catalog.models import Item as CatItem

                for raw_ln in custom_lines:
                    item_ref = raw_ln.get("item")
                    item_obj = None
                    if item_ref and str(item_ref).isdigit():
                        item_obj = CatItem.objects.filter(pk=int(item_ref)).first()
                    elif item_ref:
                        item_obj = CatItem.objects.filter(code__iexact=str(item_ref).strip()).first()
                    inv_line = SalesInvoiceLine(
                        invoice=invoice,
                        item=item_obj,
                        description=raw_ln.get("description") or (item_obj.name if item_obj else "Item"),
                        quantity=Decimal(str(raw_ln.get("quantity", 1))),
                        unit_price=Decimal(str(raw_ln.get("unit_price", 0))),
                        discount_percentage=Decimal(str(raw_ln.get("discount_percentage", 0))),
                        tax_rate=Decimal(str(raw_ln.get("tax_rate", 18))),
                    )
                    inv_line.compute_amounts(branch_state, customer_state)
                    inv_line.save()
            else:
                for q_line in quotation.lines.all():
                    inv_line = SalesInvoiceLine(
                        invoice=invoice,
                        item=q_line.item,
                        description=q_line.description,
                        quantity=q_line.quantity,
                        unit_price=q_line.unit_price,
                        discount_percentage=q_line.discount_percentage,
                        tax_rate=q_line.tax_rate,
                    )
                    inv_line.compute_amounts(branch_state, customer_state)
                    inv_line.save()

            invoice.recalculate_totals()
            invoice.save()

            if invoice.status in ["Pending", "Partial", "Paid"]:
                dispatch_sales_invoice_stock(
                    invoice,
                    user=request.user,
                    notes_prefix=f"Converted from {quotation.code} /",
                )

            if not invoice.is_non_gst and invoice.status in ["Pending", "Partial", "Paid"]:
                try:
                    post_sales_invoice_to_gl(invoice, request.user)
                except (DjangoValidationError, ValueError) as exc:
                    msg = exc.message if hasattr(exc, "message") else str(exc)
                    raise DRFValidationError({"detail": f"GL auto-posting failed for {invoice.code}: {msg}"})
                except Exception:
                    logger.exception("Deferred GL auto-posting failure while converting quotation %s to %s", quotation.code, invoice.code)

            quotation.status = "Converted"
            quotation.converted_to = invoice.code
            quotation.save(update_fields=["status", "converted_to"])

            serializer = SalesInvoiceSerializer(invoice)
            return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="send-email")
    def send_email(self, request, pk=None):
        """Dispatches the quotation to the customer's email address."""
        quotation = self.get_object()
        override_email = request.data.get("email") if isinstance(request.data, dict) else None
        subject = request.data.get("subject") if isinstance(request.data, dict) else None
        message = request.data.get("message") if isinstance(request.data, dict) else None
        res = send_quotation_email(
            quotation,
            recipient_email=override_email,
            custom_subject=subject,
            custom_message=message,
            request_user=request.user,
        )
        if res.get("success"):
            return Response(res, status=status.HTTP_200_OK)
        return Response(res, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"], url_path="convert-order")
    def convert_to_order(self, request, pk=None):
        """Converts an active/accepted quotation into a SalesOrder."""
        target = self.get_object()
        with transaction.atomic():
            quotation = (
                Quotation.objects.select_for_update(of=("self",))
                .select_related("customer", "branch", "assigned_owner")
                .prefetch_related("lines__item")
                .get(pk=target.pk)
            )
            if quotation.status == "Converted":
                return Response(
                    {"error": {"message": f"Quotation {quotation.code} has already been converted to {quotation.converted_to}."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if quotation.status in ["Rejected", "Expired"]:
                return Response(
                    {"error": {"message": f"Cannot convert quotation in '{quotation.status}' state."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            branch_state = quotation.branch.state_code if quotation.branch else None
            customer_state = quotation.customer.state_code
            so_code = SalesSequence.next_code("SO")
            order = SalesOrder.objects.create(
                code=so_code,
                customer=quotation.customer,
                branch=quotation.branch,
                quotation=quotation,
                order_date=timezone.now().date(),
                status="Confirmed",
                notes=f"Converted from quotation {quotation.code}. {quotation.notes}".strip(),
            )
            for q_line in quotation.lines.all():
                so_line = SalesOrderLine(
                    order=order,
                    item=q_line.item,
                    description=q_line.description,
                    quantity=q_line.quantity,
                    unit_price=q_line.unit_price,
                    discount_percentage=q_line.discount_percentage,
                    tax_rate=q_line.tax_rate,
                )
                so_line.compute_amounts(branch_state, customer_state)
                so_line.save()

            order.recalculate_totals()
            order.save()
            quotation.status = "Converted"
            quotation.converted_to = order.code
            quotation.save(update_fields=["status", "converted_to"])

            return Response(SalesOrderSerializer(order).data, status=status.HTTP_201_CREATED)


class QuotationTemplateViewSet(viewsets.ModelViewSet):
    """CRUD ViewSet for reusable quotation item-bundle templates."""

    queryset = QuotationTemplate.objects.prefetch_related("lines__item").all()
    serializer_class = QuotationTemplateSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Quotations"

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            from rest_framework.exceptions import NotFound
            raise NotFound(f"Quotation template '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj


class SalesOrderViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Sales Orders.
    Requires Sales module permissions.
    """

    queryset = (
        SalesOrder.objects.select_related("customer", "quotation", "branch")
        .prefetch_related("lines__item", "handover_entries", "production_orders")
        .all()
    )
    serializer_class = SalesOrderSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Sales"
    action_permissions_map = {"pdf": "View"}
    export_title = "Sales Orders"
    export_filename = "sales_orders"
    export_headers = ["Code", "Order Date", "Delivery Date", "Customer", "Status", "Total Amount"]

    def get_export_rows(self, queryset):
        return [
            [
                o.code,
                o.order_date,
                o.delivery_date or "",
                o.customer.name if o.customer else "",
                o.status,
                o.total_amount or Decimal("0.00"),
            ]
            for o in queryset
        ]

    @action(detail=True, methods=["get"], url_path="pdf")
    def pdf(self, request, pk=None):
        order = self.get_object()
        paper_size = (request.query_params.get("paper") or "A4").upper()
        return render_gst_voucher_pdf(
            order,
            doc_title="Sales Order",
            doc_date=order.order_date,
            status_label=order.status,
            party=order.customer,
            party_heading="Customer",
            meta_pairs=[
                ("Delivery Date", str(order.delivery_date or "-")),
                ("Quotation Ref", order.quotation.code if order.quotation else "-"),
                ("Branch", order.branch.name if order.branch else "-"),
            ],
            filename=f"{order.code}.pdf",
            paper_size=paper_size,
        )

    def get_queryset(self):
        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        customer_id = self.request.query_params.get("customer")
        q = self.request.query_params.get("q")

        if status_filter:
            qs = qs.filter(status=status_filter)
        if customer_id:
            parsed_cust = safe_int_param(customer_id)
            if parsed_cust is None:
                return qs.none()
            qs = qs.filter(customer_id=parsed_cust)
        if q:
            qs = qs.filter(Q(code__icontains=q) | Q(customer__name__icontains=q))
        return qs

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            from rest_framework.exceptions import NotFound
            raise NotFound(f"Sales order '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def perform_update(self, serializer):
        prev_status = serializer.instance.status
        order = serializer.save()
        if prev_status != "Delivered" and order.status == "Delivered":
            try:
                convert_sales_order_to_invoice(order, request_user=self.request.user)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning("Delivery auto-invoice trigger failed: %s", exc)

    @action(detail=True, methods=["post"], url_path="convert-to-invoice")
    def convert_to_invoice(self, request, pk=None):
        """
        Converts a confirmed/delivered sales order into a tax sales invoice.
        Executes stock reduction, GL journal entry posting, and customer email dispatch.
        """
        order = self.get_object()
        from django.core.exceptions import ValidationError
        try:
            invoice, created = convert_sales_order_to_invoice(
                order,
                request_user=request.user,
                invoice_date=request.data.get("invoice_date"),
                due_date=request.data.get("due_date"),
                notes=request.data.get("notes", ""),
            )
        except ValidationError as val_err:
            return Response(
                {"success": False, "error": str(val_err)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = SalesInvoiceSerializer(invoice)
        return Response(
            {
                "success": True,
                "created": created,
                "invoice": serializer.data,
                "message": (
                    f"Invoice {invoice.code} generated successfully from Sales Order {order.code}."
                    if created
                    else f"Sales Order {order.code} was already invoiced as {invoice.code}."
                ),
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @action(detail=True, methods=["get", "post"], url_path="handover-notes")
    def handover_notes(self, request, pk=None):
        """View or append rich-text design/production handover notes for this Sales Order."""
        from apps.core.views import handle_order_handover_request

        order = self.get_object()
        return handle_order_handover_request(request, sales_order=order)


class SalesInvoiceViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Sales Invoices.
    Requires Sales module permissions.
    """

    queryset = (
        SalesInvoice.objects.select_related(
            "customer", "sales_order", "quotation", "branch", "salesperson"
        )
        .prefetch_related("lines__item", "payments")
        .all()
    )
    serializer_class = SalesInvoiceSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Sales"
    export_title = "Sales Invoices"
    export_filename = "sales_invoices"
    export_headers = [
        "Invoice No",
        "Date",
        "Due Date",
        "Customer",
        "Status",
        "Taxable",
        "Tax",
        "Total Amount",
        "Received",
        "Balance",
    ]
    export_landscape = True

    def get_export_rows(self, queryset):
        return [
            [
                inv.code,
                inv.invoice_date,
                inv.due_date or "",
                inv.customer.name if inv.customer else "",
                inv.status,
                inv.taxable_amount or Decimal("0.00"),
                inv.tax_amount or Decimal("0.00"),
                inv.total_amount or Decimal("0.00"),
                inv.received_amount or Decimal("0.00"),
                inv.balance_amount or Decimal("0.00"),
            ]
            for inv in queryset
        ]

    @action(detail=True, methods=["get"], url_path="pdf")
    def pdf(self, request, pk=None):
        inv = self.get_object()
        paper = (request.query_params.get("paper") or "A4").upper()
        show_prev_param = request.query_params.get("show_previous_balance")
        show_prev = (
            inv.show_previous_balance
            if show_prev_param is None
            else str(show_prev_param).lower() in ("1", "true", "yes")
        )
        doc_title = sales_invoice_title(inv)
        bal_due = inv.balance_amount or Decimal("0.00")
        extra_totals: list[tuple[str, str, bool]] = [
            ("Received", fmt_inr_pdf(inv.received_amount or Decimal("0.00")), False),
            ("Balance Due", fmt_inr_pdf(bal_due), False),
        ]
        if show_prev:
            prev_bal = inv.previous_balance_snapshot or Decimal("0.00")
            extra_totals.append(("Previous Balance", fmt_inr_pdf(prev_bal), False))
            extra_totals.append(("Current Balance", fmt_inr_pdf(prev_bal + bal_due), True))

        meta_pairs: list[tuple[str, str]] = [
            ("Due Date", str(inv.due_date or "-")),
            ("Customer PO", inv.customer_po_ref or "-"),
            ("Branch", inv.branch.name if inv.branch else "-"),
        ]
        if inv.ship_to_address:
            meta_pairs.append(("Ship To", inv.ship_to_address))
        if inv.delivery_mode:
            meta_pairs.append(("Dispatch Mode", inv.delivery_mode))
        if inv.transport_name:
            meta_pairs.append(("Carrier", inv.transport_name))
        if inv.vehicle_number:
            meta_pairs.append(("Vehicle No", inv.vehicle_number))
        if inv.delivery_person:
            person_str = inv.delivery_person + (f" ({inv.delivery_person_phone})" if inv.delivery_person_phone else "")
            meta_pairs.append(("Delivery By", person_str))
        if inv.delivery_location:
            meta_pairs.append(("Destination", inv.delivery_location))
        if inv.tracking_ref:
            meta_pairs.append(("Tracking / LR", inv.tracking_ref))

        return render_gst_voucher_pdf(
            inv,
            doc_title=doc_title,
            doc_date=inv.invoice_date,
            status_label=inv.status,
            party=inv.customer,
            party_heading="Bill To",
            meta_pairs=meta_pairs,
            filename=f"{inv.code}.pdf",
            extra_totals=extra_totals,
            paper_size=paper,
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
            raise NotFound(f"Sales invoice '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        from apps.core.non_gst import request_in_non_gst_mode

        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        customer_id = self.request.query_params.get("customer")
        q = self.request.query_params.get("q")

        # Mode-scoped visibility: Normal Mode never returns Non-GST bills.
        if request_in_non_gst_mode(self.request):
            qs = qs.filter(is_non_gst=True)
        else:
            qs = qs.filter(is_non_gst=False)

        if status_filter:
            qs = qs.filter(status=status_filter)
        if customer_id:
            parsed_cust = safe_int_param(customer_id)
            if parsed_cust is None:
                return qs.none()
            qs = qs.filter(customer_id=parsed_cust)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(customer_po_ref__icontains=q)
                | Q(customer__name__icontains=q)
            )
        return qs

    def _sync_invoice_stock_and_gl(self, invoice) -> None:
        """Atomically dispatches stock and posts GL entry for confirmed GST invoices, failing closed on GL errors."""
        if invoice.status in ["Pending", "Partial", "Paid"]:
            dispatch_sales_invoice_stock(invoice, user=self.request.user)
        # Non-GST bills stay off the GST-oriented GL posting and customer GST notifications.
        if invoice.is_non_gst:
            return
        if invoice.status in ["Pending", "Partial", "Paid"]:
            try:
                post_sales_invoice_to_gl(invoice, self.request.user)
            except (DjangoValidationError, ValueError) as exc:
                msg = exc.message if hasattr(exc, "message") else str(exc)
                raise DRFValidationError({"detail": f"GL auto-posting failed for {invoice.code}: {msg}"})
            except Exception:
                logger.exception("Deferred GL auto-posting failure for invoice %s", invoice.code)

    def perform_create(self, serializer):
        with transaction.atomic():
            invoice = serializer.save()
            self._sync_invoice_stock_and_gl(invoice)
            if not invoice.is_non_gst and invoice.status in ["Pending", "Partial", "Paid"]:
                invoice_id = invoice.id
                transaction.on_commit(lambda: async_send_sales_invoice_email.delay(invoice_id))
                try:
                    from apps.communication.tasks import dispatch_invoice_whatsapp
                    transaction.on_commit(lambda: dispatch_invoice_whatsapp.delay(invoice_id))
                except Exception:
                    logger.exception("WhatsApp dispatch scheduling failed on invoice create for %s", invoice.code)

    def perform_update(self, serializer):
        with transaction.atomic():
            invoice = serializer.save()
            self._sync_invoice_stock_and_gl(invoice)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        from apps.finance.models import JournalEntry
        has_gl = JournalEntry.objects.filter(
            source_document_type="SalesInvoice", source_document_id=instance.id
        ).exists()
        if instance.status in ["Paid", "Partial", "Pending", "Cancelled"] or has_gl:
            return Response(
                {
                    "error": {
                        "message": "Posted, voided, or confirmed sales invoices are immutable financial records and cannot be deleted. Use void, a credit note, or sales return instead."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

    action_permissions_map = {
        "post_to_gl": "Edit",
        "void": "Edit",
        "pdf": "View",
        "send_email": "Create",
        "send_reminder": "Create",
        "send_batch_reminders": "Create",
    }

    @action(detail=True, methods=["post"], url_path="void")
    def void(self, request, pk=None):
        """
        Void a SalesInvoice by generating a reversing GL JournalEntry and marking status Cancelled.
        Requires any cleared receipts or sales returns to be voided/handled first.
        """
        invoice = self.get_object()
        reason = str(request.data.get("reason") or "Invoice voided").strip()

        with transaction.atomic():
            locked_inv = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
            if locked_inv.status == "Cancelled":
                return Response(
                    {"error": {"message": f"Sales invoice '{locked_inv.code}' is already voided."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if (locked_inv.received_amount or Decimal("0.00")) > Decimal("0.00") or locked_inv.payments.filter(
                status="Cleared"
            ).exists():
                return Response(
                    {"error": {"message": "Void collected customer receipts on this invoice before voiding the invoice."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if locked_inv.returns.exists():
                return Response(
                    {"error": {"message": "Cannot void a sales invoice that has sales returns."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            inv_je = JournalEntry.objects.filter(
                Q(source_document_type="SalesInvoice", source_document_id=locked_inv.id)
                | Q(idempotency_key=f"SALES-INV-{locked_inv.id}")
            ).first()
            rev_entry = None
            if inv_je and inv_je.status == "Posted" and not inv_je.is_reversed:
                try:
                    rev_entry = inv_je.reverse(
                        user=request.user,
                        narration=f"Void sales invoice {locked_inv.code}: {reason}",
                    )
                except Exception as exc:
                    transaction.set_rollback(True)
                    return Response(
                        {"error": {"message": str(exc)}},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            reverse_sales_invoice_stock(locked_inv, reason=reason, user=request.user)

            locked_inv.status = "Cancelled"
            locked_inv.balance_amount = Decimal("0.00")
            prefix_note = f"[VOID] {reason}"
            locked_inv.notes = f"{prefix_note}\n{locked_inv.notes}".strip() if locked_inv.notes else prefix_note
            locked_inv.save(update_fields=["status", "balance_amount", "notes", "updated_at"])

            actor = request.user if getattr(request.user, "is_authenticated", False) else None
            AuditLog.objects.create(
                user=actor,
                user_name=getattr(actor, "name", "System") if actor else "System",
                action="VoidSalesInvoice",
                module="Sales",
                record=locked_inv.code,
                description=(
                    f"Voided sales invoice {locked_inv.code} ({reason})"
                    + (f" with GL reversal {rev_entry.entry_number}" if rev_entry else "")
                ),
            )

        return Response(
            {
                "success": True,
                "invoice": self.get_serializer(locked_inv).data,
                "reversal_entry": rev_entry.entry_number if rev_entry else None,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="post-to-gl")
    def post_to_gl(self, request, pk=None):
        """Confirms Draft invoice if needed and posts it to the General Ledger."""
        invoice = self.get_object()
        if invoice.is_non_gst:
            return Response(
                {
                    "error": {
                        "message": "Non-GST bills cannot be posted to the GST general ledger."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if invoice.status == "Cancelled":
            return Response(
                {"error": {"message": "Cancelled invoices cannot be posted to the General Ledger."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            with transaction.atomic():
                locked = SalesInvoice.objects.select_for_update().get(pk=invoice.pk)
                if locked.status == "Draft":
                    rec = locked.received_amount or Decimal("0.00")
                    tot = locked.total_amount or Decimal("0.00")
                    locked.status = "Paid" if (rec >= tot and tot > Decimal("0.00")) else ("Partial" if rec > Decimal("0.00") else "Pending")
                    locked.save(update_fields=["status", "updated_at"])
                dispatch_sales_invoice_stock(locked, user=request.user)
                entry = post_sales_invoice_to_gl(locked, request.user)
            if entry:
                return Response({
                    "success": True,
                    "status": locked.status,
                    "message": f"Invoice {locked.code} confirmed and posted to General Ledger (Voucher: {entry.entry_number}).",
                    "entry_number": entry.entry_number,
                })
            return Response({
                "success": False,
                "message": "Invoice total amount is zero or already posted.",
            }, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.exception("Manual GL posting failed for invoice %s", invoice.code)
            return Response({
                "success": False,
                "error": str(e),
            }, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"], url_path="send-email")
    def send_email(self, request, pk=None):
        """Sends or re-sends this sales invoice to the customer via email."""
        invoice = self.get_object()
        override_email = request.data.get("email")
        res = send_sales_invoice_email(
            invoice,
            recipient_email=override_email,
            request_user=request.user,
        )
        if res.get("success"):
            return Response(res, status=status.HTTP_200_OK)
        return Response(res, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"], url_path="send-reminder")
    def send_reminder(self, request, pk=None):
        """Sends a payment overdue/balance reminder for this sales invoice to the customer."""
        invoice = self.get_object()
        override_email = request.data.get("email")
        res = send_payment_reminder_email(
            invoice,
            recipient_email=override_email,
            request_user=request.user,
        )
        if res.get("success"):
            return Response(res, status=status.HTTP_200_OK)
        return Response(res, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=["post"], url_path="send-batch-reminders")
    def send_batch_reminders(self, request):
        """Sends batch payment reminders for all invoices with outstanding balances."""
        min_balance = request.data.get("min_balance", 1.0)
        from decimal import Decimal
        try:
            min_bal_dec = Decimal(str(min_balance))
        except Exception:
            min_bal_dec = Decimal("1.00")

        res = send_batch_payment_reminders(
            min_balance=min_bal_dec,
            request_user=request.user,
        )
        return Response(res, status=status.HTTP_200_OK)




class SalesReturnViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Sales Returns (Credit Note Requests).
    Requires Sales module permissions.
    """

    queryset = (
        SalesReturn.objects.select_related("invoice", "invoice__customer")
        .prefetch_related("lines__item")
        .all()
    )
    serializer_class = SalesReturnSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Sales"
    action_permissions_map = {"approve": "Edit"}
    export_title = "Sales Returns"
    export_filename = "sales_returns"
    export_headers = ["Code", "Return Date", "Invoice", "Customer", "Status", "Total Amount"]

    def get_export_rows(self, queryset):
        return [
            [
                sr.code,
                sr.return_date,
                sr.invoice.code if sr.invoice else "",
                sr.invoice.customer.name if sr.invoice and sr.invoice.customer else "",
                sr.status,
                sr.total_amount or Decimal("0.00"),
            ]
            for sr in queryset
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
            raise NotFound(f"Sales return '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        invoice_id = self.request.query_params.get("invoice")
        q = self.request.query_params.get("q")

        if status_filter:
            qs = qs.filter(status=status_filter)
        if invoice_id:
            parsed_inv = safe_int_param(invoice_id)
            if parsed_inv is None:
                return qs.none()
            qs = qs.filter(invoice_id=parsed_inv)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(invoice__code__icontains=q)
                | Q(invoice__customer__name__icontains=q)
            )
        return qs

    def perform_create(self, serializer):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError

        requested_status = serializer.validated_data.get("status", "Pending")
        if requested_status == "Approved":
            sr = serializer.save(status="Pending")
            try:
                approve_sales_return(sr, user=self.request.user)
            except DjangoValidationError as exc:
                raise DRFValidationError({"status": exc.message if hasattr(exc, "message") else str(exc)})
        else:
            serializer.save()

    def perform_update(self, serializer):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError

        if serializer.instance.status == "Approved":
            raise DRFValidationError(
                {"status": "Approved sales returns are posted records and cannot be modified."}
            )
        requested_status = serializer.validated_data.get("status", serializer.instance.status)
        if requested_status == "Approved":
            sr = serializer.save(status="Pending")
            try:
                approve_sales_return(sr, user=self.request.user)
            except DjangoValidationError as exc:
                raise DRFValidationError({"status": exc.message if hasattr(exc, "message") else str(exc)})
        else:
            serializer.save()

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        has_gl = JournalEntry.objects.filter(
            source_document_type="SalesReturn", source_document_id=instance.id
        ).exists()
        if instance.status == "Approved" or has_gl:
            return Response(
                {
                    "error": {
                        "message": "Approved or GL-posted sales returns are immutable inventory/financial records and cannot be deleted."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        """Approves a Pending Sales Return: restores WarehouseStock, posts GL Credit Note & creates Credit Note."""
        from django.core.exceptions import ValidationError as DjangoValidationError

        sr = self.get_object()
        try:
            approved_sr, cn, gl_entry = approve_sales_return(sr, user=request.user)
        except DjangoValidationError as exc:
            return Response(
                {"error": {"message": exc.message if hasattr(exc, "message") else str(exc)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {
                "success": True,
                "sales_return": self.get_serializer(approved_sr).data,
                "credit_note": cn.code if cn else None,
                "entry_number": gl_entry.entry_number if gl_entry else None,
                "message": (
                    f"Sales return {approved_sr.code} approved: stock restored"
                    + (f", GL voucher {gl_entry.entry_number} posted" if gl_entry else "")
                    + (f", Credit Note {cn.code} issued." if cn else ".")
                ),
            },
            status=status.HTTP_200_OK,
        )


class CustomerPaymentViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Customer Payments.
    Requires Sales module permissions.
    """

    queryset = (
        CustomerPayment.objects.select_related("customer", "invoice")
        .all()
    )
    serializer_class = CustomerPaymentSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Sales"
    action_permissions_map = {"void": "Edit", "pdf": "View"}
    export_title = "Customer Receipts"
    export_filename = "customer_receipts"
    export_headers = ["Code", "Date", "Customer", "Invoice", "Mode", "Reference", "Status", "Amount"]
    export_landscape = True

    def get_export_rows(self, queryset):
        return [
            [
                p.code,
                p.payment_date,
                p.customer.name if p.customer else "",
                p.invoice.code if p.invoice else "Advance",
                p.payment_mode,
                p.reference_number or "",
                p.status,
                p.amount or Decimal("0.00"),
            ]
            for p in queryset
        ]

    @action(detail=True, methods=["get"], url_path="pdf")
    def pdf(self, request, pk=None):
        p = self.get_object()
        paper_size = (request.query_params.get("paper") or "A4").upper()
        party = p.customer
        party_lines = [party.name] if party else ["-"]
        if party and getattr(party, "gstin", None):
            party_lines.append(f"GSTIN: {party.gstin}")
        if party and (party.phone or party.email):
            party_lines.append(" · ".join(x for x in [party.phone, party.email] if x))
        return build_document_pdf_response(
            doc_title="Payment Receipt",
            doc_number=p.code,
            doc_date=str(p.payment_date),
            status_label=p.status,
            party_heading="Received From",
            party_lines=party_lines,
            meta_pairs=[
                ("Payment Mode", p.payment_mode or "-"),
                ("Reference / UTR", p.reference_number or "-"),
                ("Against Invoice", p.invoice.code if p.invoice else "Advance / On Account"),
            ],
            columns=[("Particulars", 4.0, "left"), ("Mode", 1.5, "left"), ("Reference", 2.0, "left"), ("Amount", 1.5, "right")],
            line_rows=[
                [
                    f"Payment towards {p.invoice.code}" if p.invoice else "On-account customer advance receipt",
                    p.payment_mode or "-",
                    p.reference_number or "-",
                    fmt_inr_pdf(p.amount),
                ]
            ],
            totals_rows=[("Amount Received", fmt_inr_pdf(p.amount), True)],
            filename=f"{p.code}_receipt.pdf",
            notes=p.notes or "",
            paper_size=paper_size,
        )

    @action(detail=True, methods=["post"], url_path="void")
    def void(self, request, pk=None):
        """
        Void a CustomerPayment by reversing its GL entry (if posted) and resyncing the
        linked SalesInvoice's received_amount, balance_amount, and status atomically.
        """
        target = self.get_object()
        reason = str(request.data.get("reason") or "Receipt voided").strip()

        with transaction.atomic():
            locked_payment = CustomerPayment.objects.select_for_update().get(pk=target.pk)
            pay_je = JournalEntry.objects.filter(
                Q(source_document_type="CustomerPayment", source_document_id=locked_payment.id)
                | Q(idempotency_key=f"CUST-PAY-{locked_payment.id}")
            ).first()
            already_voided = (
                (pay_je and pay_je.is_reversed)
                or (
                    locked_payment.status == "Bounced"
                    and "[VOID]" in (locked_payment.notes or "")
                )
            )
            if already_voided:
                return Response(
                    {"error": {"message": f"Customer payment '{locked_payment.code}' has already been voided."}},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            rev_entry = None
            if pay_je and pay_je.status == "Posted" and not pay_je.is_reversed:
                try:
                    rev_entry = pay_je.reverse(
                        user=request.user,
                        narration=f"Void customer payment {locked_payment.code}: {reason}",
                    )
                except Exception as exc:
                    transaction.set_rollback(True)
                    return Response(
                        {"error": {"message": str(exc)}},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            if locked_payment.invoice_id and locked_payment.status == "Cleared":
                locked_inv = SalesInvoice.objects.select_for_update().get(pk=locked_payment.invoice_id)
                new_received = max(
                    Decimal("0.00"),
                    (locked_inv.received_amount or Decimal("0.00"))
                    - (locked_payment.amount or Decimal("0.00")),
                )
                CustomerPaymentSerializer.sync_invoice_receipt_totals(locked_inv, new_received)

            locked_payment.status = "Bounced"
            prefix_note = f"[VOID] {reason}"
            locked_payment.notes = (
                f"{prefix_note}\n{locked_payment.notes}".strip() if locked_payment.notes else prefix_note
            )
            locked_payment.save(update_fields=["status", "notes", "updated_at"])

            actor = request.user if getattr(request.user, "is_authenticated", False) else None
            AuditLog.objects.create(
                user=actor,
                user_name=getattr(actor, "name", "System") if actor else "System",
                action="VoidCustomerPayment",
                module="Sales",
                record=locked_payment.code,
                description=(
                    f"Voided customer payment {locked_payment.code} ({locked_payment.amount:.2f} INR: {reason})"
                    + (f" with GL reversal {rev_entry.entry_number}" if rev_entry else "")
                ),
            )

        return Response(
            {
                "success": True,
                "payment": self.get_serializer(locked_payment).data,
                "reversal_entry": rev_entry.entry_number if rev_entry else None,
            },
            status=status.HTTP_200_OK,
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
            raise NotFound(f"Customer payment '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        customer_id = self.request.query_params.get("customer")
        invoice_id = self.request.query_params.get("invoice")
        q = self.request.query_params.get("q")

        if status_filter:
            qs = qs.filter(status=status_filter)
        if customer_id:
            parsed_cust = safe_int_param(customer_id)
            if parsed_cust is None:
                return qs.none()
            qs = qs.filter(customer_id=parsed_cust)
        if invoice_id:
            parsed_inv = safe_int_param(invoice_id)
            if parsed_inv is None:
                return qs.none()
            qs = qs.filter(invoice_id=parsed_inv)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(customer__name__icontains=q)
                | Q(invoice__code__icontains=q)
                | Q(reference_number__icontains=q)
            )
        return qs

    def _handle_cleared_payment(self, payment):
        try:
            post_customer_payment_to_gl(payment, self.request.user)
        except (DjangoValidationError, ValueError) as exc:
            msg = exc.message if hasattr(exc, "message") else str(exc)
            raise DRFValidationError({"detail": f"GL auto-posting failed for receipt {payment.code}: {msg}"})
        except Exception:
            logger.exception("Deferred GL auto-posting failure for receipt %s", payment.code)

        from apps.core.models import SystemSetting
        sales_setting = SystemSetting.objects.filter(section="sales").first()
        setting_data = sales_setting.data if sales_setting and sales_setting.data else {}
        auto_receipt = setting_data.get("auto_send_payment_receipt", True)

        if auto_receipt:
            payment_id = payment.id
            req_user = self.request.user

            def _notify():
                try:
                    send_customer_payment_receipt_email(payment, request_user=req_user)
                except Exception:
                    logger.exception("Payment receipt email failed for %s", payment_id)
                try:
                    from apps.communication.tasks import dispatch_payment_receipt_whatsapp
                    dispatch_payment_receipt_whatsapp.delay(payment_id)
                except Exception:
                    logger.exception("WhatsApp payment receipt scheduling failed for %s", payment_id)

            transaction.on_commit(_notify)

    def perform_create(self, serializer):
        with transaction.atomic():
            payment = serializer.save()
            if payment.status == "Cleared":
                self._handle_cleared_payment(payment)

    def perform_update(self, serializer):
        with transaction.atomic():
            payment = serializer.save()
            if payment.status == "Cleared":
                self._handle_cleared_payment(payment)

    def destroy(self, request, *args, **kwargs):
        target = self.get_object()
        with transaction.atomic():
            locked_payment = CustomerPayment.objects.select_for_update().get(pk=target.pk)
            has_gl = JournalEntry.objects.filter(
                Q(source_document_type="CustomerPayment", source_document_id=locked_payment.id)
                | Q(idempotency_key=f"CUST-PAY-{locked_payment.id}")
            ).exists()
            if has_gl:
                return Response(
                    {
                        "detail": (
                            "Cannot delete a customer payment already posted to the General Ledger."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if locked_payment.invoice_id and locked_payment.status == "Cleared":
                locked_inv = SalesInvoice.objects.select_for_update().get(pk=locked_payment.invoice_id)
                new_received = max(
                    Decimal("0.00"),
                    (locked_inv.received_amount or Decimal("0.00"))
                    - (locked_payment.amount or Decimal("0.00")),
                )
                CustomerPaymentSerializer.sync_invoice_receipt_totals(locked_inv, new_received)
            locked_payment.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_path="post-to-gl")
    def post_to_gl(self, request, pk=None):
        """Manually posts this customer payment receipt to the General Ledger."""
        payment = self.get_object()
        try:
            entry = post_customer_payment_to_gl(payment, request.user)
            if entry:
                return Response({
                    "success": True,
                    "message": f"Successfully posted to General Ledger (Voucher: {entry.entry_number}).",
                    "entry_number": entry.entry_number,
                })
            return Response({
                "success": False,
                "message": "Payment is not cleared or already posted.",
            }, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({
                "success": False,
                "error": str(e),
            }, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"], url_path="send-receipt")
    def send_receipt(self, request, pk=None):
        """Sends or re-sends official payment receipt to the customer via email."""
        payment = self.get_object()
        override_email = request.data.get("email")
        res = send_customer_payment_receipt_email(
            payment,
            recipient_email=override_email,
            request_user=request.user,
        )
        if res.get("success"):
            return Response(res, status=status.HTTP_200_OK)
        return Response(res, status=status.HTTP_400_BAD_REQUEST)



class CreditNoteViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Credit Notes.
    Requires Sales module permissions.
    """

    queryset = (
        CreditNote.objects.select_related("customer", "invoice", "sales_return")
        .all()
    )
    serializer_class = CreditNoteSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Sales"
    action_permissions_map = {"pdf": "View", "post_to_gl": "Edit"}
    export_title = "Credit Notes"
    export_filename = "credit_notes"
    export_headers = ["Code", "Issue Date", "Customer", "Invoice", "Reason", "Status", "Amount"]

    def get_export_rows(self, queryset):
        return [
            [
                cn.code,
                cn.note_date,
                cn.customer.name if cn.customer else "",
                cn.invoice.code if cn.invoice else "",
                cn.reason or "",
                cn.status,
                cn.amount or Decimal("0.00"),
            ]
            for cn in queryset
        ]

    @action(detail=True, methods=["get"], url_path="pdf")
    def pdf(self, request, pk=None):
        cn = self.get_object()
        paper_size = (request.query_params.get("paper") or "A4").upper()
        party = cn.customer
        party_lines = [party.name] if party else ["-"]
        if party and getattr(party, "gstin", None):
            party_lines.append(f"GSTIN: {party.gstin}")
        return build_document_pdf_response(
            doc_title="Credit Note",
            doc_number=cn.code,
            doc_date=str(cn.note_date),
            status_label=cn.status,
            party_heading="Issued To",
            party_lines=party_lines,
            meta_pairs=[
                ("Against Invoice", cn.invoice.code if cn.invoice else "-"),
                ("Sales Return", cn.sales_return.code if cn.sales_return else "-"),
            ],
            columns=[("Reason / Particulars", 5.5, "left"), ("Status", 1.5, "left"), ("Credit Amount", 2.0, "right")],
            line_rows=[[cn.reason or "Credit note adjustment", cn.status, fmt_inr_pdf(cn.amount)]],
            totals_rows=[("Total Credit", fmt_inr_pdf(cn.amount), True)],
            filename=f"{cn.code}.pdf",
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
            raise NotFound(f"Credit note '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        customer_id = self.request.query_params.get("customer")
        invoice_id = self.request.query_params.get("invoice")
        q = self.request.query_params.get("q")

        if status_filter:
            qs = qs.filter(status=status_filter)
        if customer_id:
            parsed_cust = safe_int_param(customer_id)
            if parsed_cust is None:
                return qs.none()
            qs = qs.filter(customer_id=parsed_cust)
        if invoice_id:
            parsed_inv = safe_int_param(invoice_id)
            if parsed_inv is None:
                return qs.none()
            qs = qs.filter(invoice_id=parsed_inv)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(customer__name__icontains=q)
                | Q(invoice__code__icontains=q)
                | Q(reason__icontains=q)
            )
        return qs

    def perform_create(self, serializer):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError

        requested_status = serializer.validated_data.get("status", "Pending")
        if requested_status in ("Adjusted", "Refunded"):
            cn = serializer.save(status="Pending")
            try:
                post_or_adjust_credit_note(cn, target_status=requested_status, user=self.request.user)
            except DjangoValidationError as exc:
                raise DRFValidationError({"status": exc.message if hasattr(exc, "message") else str(exc)})
        else:
            serializer.save()

    def perform_update(self, serializer):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from rest_framework.exceptions import ValidationError as DRFValidationError

        if serializer.instance.status in ("Adjusted", "Refunded"):
            raise DRFValidationError(
                {"status": "Posted credit notes are immutable financial records and cannot be modified."}
            )
        requested_status = serializer.validated_data.get("status", serializer.instance.status)
        if requested_status in ("Adjusted", "Refunded"):
            cn = serializer.save(status="Pending")
            try:
                post_or_adjust_credit_note(cn, target_status=requested_status, user=self.request.user)
            except DjangoValidationError as exc:
                raise DRFValidationError({"status": exc.message if hasattr(exc, "message") else str(exc)})
        else:
            serializer.save()

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        has_gl = JournalEntry.objects.filter(
            source_document_type="CreditNote", source_document_id=instance.id
        ).exists()
        if instance.status in ("Adjusted", "Refunded") or has_gl:
            return Response(
                {
                    "error": {
                        "message": "Adjusted, refunded, or GL-posted credit notes cannot be deleted."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="post-to-gl")
    def post_to_gl(self, request, pk=None):
        """Confirms a Pending Credit Note as Adjusted/Refunded, updates invoice balance, and posts GL."""
        from django.core.exceptions import ValidationError as DjangoValidationError

        cn = self.get_object()
        target_status = str(request.data.get("status") or "Adjusted").strip()
        try:
            posted_cn, gl_entry = post_or_adjust_credit_note(
                cn, target_status=target_status, user=request.user
            )
        except DjangoValidationError as exc:
            return Response(
                {"error": {"message": exc.message if hasattr(exc, "message") else str(exc)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {
                "success": True,
                "credit_note": self.get_serializer(posted_cn).data,
                "entry_number": gl_entry.entry_number if gl_entry else None,
                "message": (
                    f"Credit Note {posted_cn.code} marked {posted_cn.status}"
                    + (f" and posted to General Ledger ({gl_entry.entry_number})." if gl_entry else ".")
                ),
            },
            status=status.HTTP_200_OK,
        )


class SalesAttachmentViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for Sales Attachments.
    Requires Sales or Quotations module permissions.
    """

    queryset = (
        SalesAttachment.objects.select_related("customer", "invoice", "quotation")
        .all()
    )
    serializer_class = SalesAttachmentSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["Sales", "Quotations"]

    def get_queryset(self):
        qs = super().get_queryset()
        category = self.request.query_params.get("category")
        customer_id = self.request.query_params.get("customer")
        invoice_id = self.request.query_params.get("invoice")
        quotation_id = self.request.query_params.get("quotation")
        q = self.request.query_params.get("q")

        if category:
            qs = qs.filter(category=category)
        if customer_id:
            parsed_cust = safe_int_param(customer_id)
            if parsed_cust is None:
                return qs.none()
            qs = qs.filter(customer_id=parsed_cust)
        if invoice_id:
            parsed_inv = safe_int_param(invoice_id)
            if parsed_inv is None:
                return qs.none()
            qs = qs.filter(invoice_id=parsed_inv)
        if quotation_id:
            parsed_qt = safe_int_param(quotation_id)
            if parsed_qt is None:
                return qs.none()
            qs = qs.filter(quotation_id=parsed_qt)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(name__icontains=q)
                | Q(customer__name__icontains=q)
                | Q(invoice__code__icontains=q)
                | Q(record_ref__icontains=q)
            )
        return qs


class LeadViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for CRM Leads.
    Allows managing sales pipeline stages and converting leads into customers.
    """

    queryset = Lead.objects.select_related("customer").all()
    serializer_class = LeadSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["CRM", "Sales"]

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=int(lookup)).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            from rest_framework.exceptions import NotFound
            raise NotFound(f"Lead '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        stage = self.request.query_params.get("stage")
        lead_type = self.request.query_params.get("type") or self.request.query_params.get("lead_type")
        owner = self.request.query_params.get("owner")
        q = self.request.query_params.get("q")

        if stage:
            qs = qs.filter(stage=stage)
        if lead_type:
            qs = qs.filter(lead_type=lead_type)
        if owner:
            qs = qs.filter(owner__icontains=owner)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(name__icontains=q)
                | Q(org__icontains=q)
                | Q(city__icontains=q)
                | Q(phone__icontains=q)
                | Q(owner__icontains=q)
            )
        return qs

    @action(detail=True, methods=["post", "patch"], url_path="move-stage")
    def move_stage(self, request, pk=None):
        """Quick endpoint to transition lead pipeline stage."""
        lead = self.get_object()
        new_stage = request.data.get("stage")
        if not new_stage:
            return Response({"error": "Stage is required"}, status=status.HTTP_400_BAD_REQUEST)
        valid_stages = [s[0] for s in Lead.STAGE_CHOICES]
        if new_stage not in valid_stages:
            return Response(
                {"error": f"Invalid stage. Choices: {valid_stages}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        lead.stage = new_stage
        lead.save(update_fields=["stage", "updated_at"])
        return Response(LeadSerializer(lead).data)

    @action(detail=True, methods=["post"], url_path="convert-to-customer")
    def convert_to_customer(self, request, pk=None):
        """Converts lead into active Customer party."""
        from apps.parties.models import Customer
        from apps.parties.serializers import CustomerSerializer

        lead = self.get_object()
        if lead.customer:
            return Response(
                {"message": "Lead already converted", "customer": CustomerSerializer(lead.customer).data},
                status=status.HTTP_200_OK,
            )

        with transaction.atomic():
            from django.contrib.auth import get_user_model
            User = get_user_model()
            matched_owner = User.objects.filter(name__icontains=lead.owner).first()

            code = SalesSequence.next_code("CUS")
            customer = Customer.objects.create(
                code=code,
                name=lead.org,
                customer_type=lead.lead_type if lead.lead_type in ["School", "College", "Institution", "Business", "Distributor", "Individual"] else "Business",
                contact_person=lead.name,
                phone=lead.phone,
                city=lead.city,
                state="Kerala",
                assigned_owner=matched_owner,
                status="Active",
            )
            lead.customer = customer
            lead.stage = "Converted"
            lead.save(update_fields=["customer", "stage", "updated_at"])

        return Response(
            {
                "message": f"Lead {lead.org} converted to customer {customer.code}",
                "customer": CustomerSerializer(customer).data,
                "lead": LeadSerializer(lead).data,
            },
            status=status.HTTP_201_CREATED,
        )


class SalesFollowUpViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for CRM Follow-up tasks.
    """

    queryset = SalesFollowUp.objects.select_related("lead").all()
    serializer_class = SalesFollowUpSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["CRM", "Sales"]

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=int(lookup)).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            from rest_framework.exceptions import NotFound
            raise NotFound(f"Follow-up '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        status_param = self.request.query_params.get("status")
        follow_type = self.request.query_params.get("type") or self.request.query_params.get("follow_up_type")
        assigned = self.request.query_params.get("assigned")
        q = self.request.query_params.get("q")

        if status_param:
            qs = qs.filter(status=status_param)
        if follow_type:
            qs = qs.filter(follow_up_type=follow_type)
        if assigned:
            qs = qs.filter(assigned__icontains=assigned)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(customer__icontains=q)
                | Q(contact__icontains=q)
                | Q(notes__icontains=q)
                | Q(assigned__icontains=q)
            )
        return qs

    @action(detail=True, methods=["post", "patch"], url_path="mark-complete")
    def mark_complete(self, request, pk=None):
        """Marks a follow-up task as Completed."""
        follow_up = self.get_object()
        follow_up.status = "Completed"
        follow_up.save(update_fields=["status", "updated_at"])
        return Response(SalesFollowUpSerializer(follow_up).data)


class CrmActivityViewSet(viewsets.ViewSet):
    """
    Read-only unified CRM Activity feed combining real Follow-ups, Quotations,
    Sales Invoices, Customer Payments, and WhatsApp/Email communications.
    Requires CRM or Sales View permissions.
    """

    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["CRM", "Sales"]

    def perform_content_negotiation(self, request, force=False):
        if getattr(self, "action", None) == "export":
            renderers = self.get_renderers()
            if renderers:
                return (renderers[0], renderers[0].media_type)
        return super().perform_content_negotiation(request, force=force)

    @staticmethod
    def _format_when(dt_or_date) -> tuple[str, str]:
        if dt_or_date is None:
            return ("", "")
        if hasattr(dt_or_date, "hour"):
            local_dt = timezone.localtime(dt_or_date) if timezone.is_aware(dt_or_date) else dt_or_date
            return (local_dt.strftime("%d %b %Y, %I:%M %p"), local_dt.isoformat())
        return (dt_or_date.strftime("%d %b %Y"), dt_or_date.isoformat())

    def _collect_activities(self, request) -> list[dict]:
        from apps.communication.models import WhatsAppMessage
        from apps.core.non_gst import request_in_non_gst_mode
        from apps.parties.models import Customer

        kind_filter = (request.query_params.get("kind") or "").strip()
        q = (request.query_params.get("q") or "").strip().lower()
        customer_param = (request.query_params.get("customer") or "").strip()
        limit = safe_int_param(request.query_params.get("limit")) or 100
        limit = max(1, min(limit, 200))
        non_gst = request_in_non_gst_mode(request)

        target_customer = None
        if customer_param:
            if customer_param.isdigit():
                target_customer = Customer.objects.filter(pk=int(customer_param)).first()
            else:
                target_customer = Customer.objects.filter(code__iexact=customer_param).first()
            if target_customer is None:
                return []

        fetch_cap = limit if not kind_filter else max(limit, 100)
        items: list[dict] = []

        # 1. Follow-ups (Call, Message, Email, Follow-up)
        follow_map = {
            "Call": "Call",
            "WhatsApp": "Message",
            "Email": "Email",
            "Visit": "Follow-up",
            "Meeting": "Follow-up",
        }
        if not kind_filter or kind_filter in ("Call", "Message", "Email", "Follow-up"):
            fu_qs = SalesFollowUp.objects.select_related("lead", "lead__customer").order_by(
                "-scheduled_date", "-id"
            )
            if target_customer:
                fu_qs = fu_qs.filter(
                    Q(lead__customer=target_customer)
                    | Q(customer__iexact=target_customer.name)
                )
            for f in fu_qs[:fetch_cap]:
                kind = follow_map.get(f.follow_up_type, "Follow-up")
                if kind_filter and kind != kind_filter:
                    continue
                cust_code = (
                    f.lead.customer.code
                    if f.lead and f.lead.customer_id
                    else ""
                )
                when, iso = self._format_when(f.created_at or f.scheduled_date)
                note_part = f": {f.notes}" if f.notes else ""
                items.append(
                    {
                        "id": f"FU-{f.id}",
                        "kind": kind,
                        "when": when,
                        "iso": iso,
                        "customer": f.customer,
                        "customerId": cust_code,
                        "text": f"{f.follow_up_type} ({f.status}){note_part}",
                        "by": f.assigned or "Sales Team",
                    }
                )

        # 2. Quotations
        if not kind_filter or kind_filter == "Quotation":
            qt_qs = Quotation.objects.select_related("customer", "assigned_owner").order_by(
                "-quotation_date", "-id"
            )
            if target_customer:
                qt_qs = qt_qs.filter(customer=target_customer)
            for qt in qt_qs[:fetch_cap]:
                when, iso = self._format_when(qt.created_at or qt.quotation_date)
                items.append(
                    {
                        "id": f"QT-{qt.id}",
                        "kind": "Quotation",
                        "when": when,
                        "iso": iso,
                        "customer": qt.customer.name if qt.customer else "",
                        "customerId": qt.customer.code if qt.customer else "",
                        "text": f"Quotation {qt.code} · {qt.status} (₹{qt.total_amount:,.2f})",
                        "by": qt.assigned_owner.name if qt.assigned_owner else "Sales Team",
                    }
                )

        # 3. Sales Invoices
        if not kind_filter or kind_filter == "Sale":
            inv_qs = (
                SalesInvoice.objects.select_related("customer", "salesperson")
                .filter(is_non_gst=non_gst)
                .exclude(status="Cancelled")
                .order_by("-invoice_date", "-id")
            )
            if target_customer:
                inv_qs = inv_qs.filter(customer=target_customer)
            for inv in inv_qs[:fetch_cap]:
                when, iso = self._format_when(inv.created_at or inv.invoice_date)
                items.append(
                    {
                        "id": f"INV-{inv.id}",
                        "kind": "Sale",
                        "when": when,
                        "iso": iso,
                        "customer": inv.customer.name if inv.customer else "",
                        "customerId": inv.customer.code if inv.customer else "",
                        "text": f"Invoice {inv.code} · {inv.status} (₹{inv.total_amount:,.2f})",
                        "by": inv.salesperson.name if inv.salesperson else "Sales Team",
                    }
                )

        # 4. Customer Payments
        if not kind_filter or kind_filter == "Payment":
            pay_qs = (
                CustomerPayment.objects.select_related("customer", "invoice")
                .exclude(status="Bounced")
                .filter(Q(invoice__isnull=True) | Q(invoice__is_non_gst=non_gst))
                .order_by("-payment_date", "-id")
            )
            if target_customer:
                pay_qs = pay_qs.filter(customer=target_customer)
            for p in pay_qs[:fetch_cap]:
                when, iso = self._format_when(p.created_at or p.payment_date)
                inv_ref = f" against {p.invoice.code}" if p.invoice else ""
                items.append(
                    {
                        "id": f"PAY-{p.id}",
                        "kind": "Payment",
                        "when": when,
                        "iso": iso,
                        "customer": p.customer.name if p.customer else "",
                        "customerId": p.customer.code if p.customer else "",
                        "text": f"{p.payment_mode} receipt {p.code} (₹{p.amount:,.2f}){inv_ref}",
                        "by": "Accounts",
                    }
                )

        # 5. Outbound / Inbound WhatsApp & Email Communications
        if not kind_filter or kind_filter in ("Message", "Email"):
            msg_qs = WhatsAppMessage.objects.select_related("customer").order_by("-created_at", "-id")
            if target_customer:
                msg_qs = msg_qs.filter(
                    Q(customer=target_customer)
                    | Q(recipient_name__iexact=target_customer.name)
                )
            for m in msg_qs[:fetch_cap]:
                kind = "Message" if m.channel == "WhatsApp" else "Email"
                if kind_filter and kind != kind_filter:
                    continue
                when, iso = self._format_when(m.dispatched_at or m.created_at)
                doc_part = f" ({m.document_reference})" if m.document_reference else ""
                items.append(
                    {
                        "id": f"MSG-{m.id}",
                        "kind": kind,
                        "when": when,
                        "iso": iso,
                        "customer": m.customer.name if m.customer else m.recipient_name,
                        "customerId": m.customer.code if m.customer else "",
                        "text": f"{m.message_type}{doc_part} · {m.status}",
                        "by": m.trigger_type or "Communication",
                    }
                )

        if q:
            items = [
                it
                for it in items
                if q in f"{it['text']} {it['customer']} {it['by']} {it['kind']}".lower()
            ]

        items.sort(key=lambda x: x["iso"] or "", reverse=True)
        return items[:limit]

    def list(self, request):
        items = self._collect_activities(request)
        return Response({"count": len(items), "results": items})

    @action(detail=False, methods=["get"], url_path="export")
    def export(self, request):
        fmt = (request.query_params.get("format") or "csv").strip().lower()
        items = self._collect_activities(request)
        rows = [
            [it["when"], it["kind"], it["customer"], it["text"].replace("₹", "Rs. "), it["by"]]
            for it in items
        ]
        try:
            return export_tabular_response(
                fmt,
                title="CRM Activities",
                subtitle=f"Total records: {len(rows)}",
                sheet_name="CRM Activities",
                headers=["When", "Type", "Customer", "Details", "By"],
                rows=rows,
                filename_stem="crm_activities",
            )
        except ValueError as exc:
            return Response({"error": {"message": str(exc)}}, status=400)

