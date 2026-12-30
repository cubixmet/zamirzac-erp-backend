"""
API views for Category, Unit of Measure, Item, and Bill of Materials (BOM).
Conforms strictly to frontend contracts in src/data/ops.ts.
"""

from django.db.models import Count, Max, Prefetch, ProtectedError, Q, Sum
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.catalog.models import (
    BillOfMaterials,
    BOMLine,
    Category,
    CustomerReserveMovement,
    CustomerReserveStock,
    Item,
    StockMovement,
    StockTransfer,
    UnitOfMeasure,
    WarehouseStock,
)
from apps.catalog.serializers import (
    BillOfMaterialsSerializer,
    CategorySerializer,
    CustomerReserveStockSerializer,
    ItemSerializer,
    StockMovementCreateSerializer,
    StockMovementSerializer,
    StockTransferSerializer,
    UnitOfMeasureSerializer,
    WarehouseStockSerializer,
)
from apps.catalog.services import record_stock_movement
from apps.common.exports import TabularExportMixin
from apps.common.permissions import HasERPModulePermission
from apps.common.utils import safe_date_param, safe_int_param


def _safe_protected_destroy(viewset, instance, entity_label: str):
    """Delete a catalog master row or return 400 if items/documents reference it."""
    try:
        instance.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
    except ProtectedError:
        return Response(
            {
                "error": {
                    "message": f"Cannot delete {entity_label} '{instance}' because catalog items depend on it."
                }
            },
            status=status.HTTP_400_BAD_REQUEST,
        )


class CategoryViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for managing product and material categories.
    Requires Inventory module permissions.
    """

    queryset = Category.objects.select_related("parent").all()
    serializer_class = CategorySerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Inventory"

    def get_queryset(self):
        qs = super().get_queryset()
        q = self.request.query_params.get("q")
        if q:
            qs = qs.filter(name__icontains=q)
        return qs

    def destroy(self, request, *args, **kwargs):
        return _safe_protected_destroy(self, self.get_object(), "category")


class UnitOfMeasureViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for managing units of measure (UOM).
    Requires Inventory module permissions.
    """

    queryset = UnitOfMeasure.objects.all()
    serializer_class = UnitOfMeasureSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Inventory"

    def destroy(self, request, *args, **kwargs):
        return _safe_protected_destroy(self, self.get_object(), "unit of measure")


class ItemViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for catalog items (Raw Materials, Finished Goods, Consumables, Services).
    Requires Inventory module permissions.
    """

    queryset = (
        Item.objects.select_related("category", "uom", "primary_supplier")
        .with_stock_analytics()
        .prefetch_related(
            Prefetch(
                "used_in_boms",
                queryset=BOMLine.objects.select_related("bom__finished_good").filter(
                    bom__is_active=True
                ),
            )
        )
        .all()
    )
    serializer_class = ItemSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["Inventory", "Sales", "Purchase", "Manufacturing"]
    export_title = "Inventory Catalog"
    export_filename = "inventory_items"
    export_headers = ["Code", "Name", "Type", "Category", "UOM", "Purchase Price", "Selling Price", "Tax %", "Stock Qty", "Status"]
    export_landscape = True

    def get_export_rows(self, queryset):
        from decimal import Decimal

        return [
            [
                it.code,
                it.name,
                it.item_type,
                it.category.name if it.category else "",
                it.uom.code if it.uom else "",
                it.purchase_price or Decimal("0.00"),
                it.selling_price or Decimal("0.00"),
                it.default_tax_rate or Decimal("0.00"),
                getattr(it, "annotated_current_stock", None) or Decimal("0.00"),
                it.status,
            ]
            for it in queryset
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
            raise NotFound(f"Item '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj


    def get_queryset(self):
        qs = super().get_queryset()
        item_type = self.request.query_params.get("type")
        category_id = self.request.query_params.get("category")
        status_filter = self.request.query_params.get("status")
        q = self.request.query_params.get("q")

        if item_type and item_type != "all":
            qs = qs.filter(item_type=item_type)
        if category_id and category_id != "all":
            parsed_cat = safe_int_param(category_id)
            if parsed_cat is None:
                return qs.none()
            qs = qs.filter(category_id=parsed_cat)
        if status_filter:
            qs = qs.filter(status=status_filter)
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(code__icontains=q) | Q(aliases__icontains=q))
        return qs


class BillOfMaterialsViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for Bill of Materials (BOM) recipes.
    Requires Manufacturing module permissions.
    """

    queryset = (
        BillOfMaterials.objects.select_related("finished_good")
        .prefetch_related("lines__component_item")
        .all()
    )
    serializer_class = BillOfMaterialsSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Manufacturing"

    def get_queryset(self):
        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        finished_good_id = self.request.query_params.get("finished_good")
        q = self.request.query_params.get("q")

        if status_filter:
            qs = qs.filter(status=status_filter)
        if finished_good_id:
            parsed_fg = safe_int_param(finished_good_id)
            if parsed_fg is None:
                return qs.none()
            qs = qs.filter(finished_good_id=parsed_fg)
        if q:
            qs = qs.filter(Q(code__icontains=q) | Q(finished_good__name__icontains=q))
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
            raise NotFound(f"Bill of Materials '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj


class WarehouseStockViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Read-only ViewSet for authoritative warehouse stock balances.
    Stock balances can only change via validated StockMovement transactions.
    Requires Inventory module permissions.
    """

    queryset = (
        WarehouseStock.objects.select_related("item", "item__category", "item__uom", "branch")
        .all()
    )
    serializer_class = WarehouseStockSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Inventory"

    def get_queryset(self):
        qs = super().get_queryset()
        branch_param = self.request.query_params.get("branch")
        item_param = self.request.query_params.get("item")
        item_type = self.request.query_params.get("type")
        q = self.request.query_params.get("q")

        if branch_param and branch_param != "all":
            parsed_branch = safe_int_param(branch_param)
            if parsed_branch is not None and str(branch_param).strip().isdigit():
                qs = qs.filter(branch_id=parsed_branch)
            else:
                qs = qs.filter(
                    Q(branch__code__iexact=branch_param) | Q(branch__name__iexact=branch_param)
                )

        if item_param and item_param != "all":
            parsed_item = safe_int_param(item_param)
            if parsed_item is not None and str(item_param).strip().isdigit():
                qs = qs.filter(item_id=parsed_item)
            else:
                qs = qs.filter(item__code__iexact=item_param)

        if item_type and item_type != "all":
            qs = qs.filter(item__item_type=item_type)

        if q:
            qs = qs.filter(
                Q(item__name__icontains=q)
                | Q(item__code__icontains=q)
                | Q(branch__name__icontains=q)
                | Q(branch__code__icontains=q)
            )

        return qs


class StockMovementViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    ViewSet for immutable stock movement ledger.
    Supports querying history with rich filters and posting new approved movements (e.g. stock adjustments).
    Requires Inventory module permissions.
    """

    queryset = (
        StockMovement.objects.select_related(
            "item", "item__uom", "branch", "created_by"
        ).all()
    )
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Inventory"
    http_method_names = ["get", "post", "head", "options"]
    export_title = "Stock Movements"
    export_filename = "stock_movements"
    export_headers = ["Date", "Item Code", "Item Name", "Branch", "Movement Type", "Direction", "Quantity", "Unit Cost", "Reference"]
    export_landscape = True

    def get_export_rows(self, queryset):
        from decimal import Decimal

        return [
            [
                mv.created_at.strftime("%Y-%m-%d %H:%M") if mv.created_at else "",
                mv.item.code if mv.item else "",
                mv.item.name if mv.item else "",
                mv.branch.name if mv.branch else "",
                mv.movement_type,
                mv.direction,
                mv.quantity or Decimal("0.00"),
                mv.unit_cost or Decimal("0.00"),
                mv.reference_document or "",
            ]
            for mv in queryset
        ]

    def get_serializer_class(self):
        if self.action in ("create",):
            return StockMovementCreateSerializer
        return StockMovementSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        branch_param = self.request.query_params.get("branch")
        item_param = self.request.query_params.get("item")
        movement_type = self.request.query_params.get("movement_type")
        direction = self.request.query_params.get("direction")
        ref_doc = self.request.query_params.get("reference_document")
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")
        q = self.request.query_params.get("q")

        if branch_param and branch_param != "all":
            parsed_branch = safe_int_param(branch_param)
            if parsed_branch is not None and str(branch_param).strip().isdigit():
                qs = qs.filter(branch_id=parsed_branch)
            else:
                qs = qs.filter(
                    Q(branch__code__iexact=branch_param) | Q(branch__name__iexact=branch_param)
                )

        if item_param and item_param != "all":
            parsed_item = safe_int_param(item_param)
            if parsed_item is not None and str(item_param).strip().isdigit():
                qs = qs.filter(item_id=parsed_item)
            else:
                qs = qs.filter(item__code__iexact=item_param)

        if movement_type and movement_type != "all":
            qs = qs.filter(movement_type=movement_type)

        if direction:
            qs = qs.filter(direction=direction.upper())

        if ref_doc:
            qs = qs.filter(reference_document__icontains=ref_doc)

        if date_from:
            parsed_from = safe_date_param(date_from)
            if parsed_from is None:
                return qs.none()
            qs = qs.filter(created_at__date__gte=parsed_from)

        if date_to:
            parsed_to = safe_date_param(date_to)
            if parsed_to is None:
                return qs.none()
            qs = qs.filter(created_at__date__lte=parsed_to)

        if q:
            qs = qs.filter(
                Q(item__name__icontains=q)
                | Q(item__code__icontains=q)
                | Q(reference_document__icontains=q)
                | Q(notes__icontains=q)
            )

        return qs

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        movement = serializer.save()
        output_serializer = StockMovementSerializer(movement)
        from rest_framework import status
        return Response(output_serializer.data, status=status.HTTP_201_CREATED)


class StockTransferViewSet(viewsets.ModelViewSet):
    """
    ViewSet for inter-warehouse stock transfers and external stock loan challans.
    Atomic ledger postings are coordinated on create.
    """

    queryset = StockTransfer.objects.select_related("item", "item__uom", "from_branch", "to_branch", "created_by").all()
    serializer_class = StockTransferSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Inventory"
    http_method_names = ["get", "post", "head", "options"]

    @action(detail=True, methods=["get"], url_path="pdf")
    def pdf(self, request, pk=None):
        from decimal import Decimal
        from apps.common.exports import build_document_pdf_response, fmt_inr_pdf

        trf = self.get_object()
        paper = (request.query_params.get("paper") or "A4").upper()
        unit_val = trf.unit_value or Decimal("0.00")
        total_val = (trf.quantity or Decimal("0")) * unit_val
        title_map = {
            "Internal": "Stock Transfer Challan",
            "Loan Out": "Stock Loan Issue Bill / Challan",
            "Loan In": "Borrowed Stock Receipt Challan",
            "Loan Return": "Stock Loan Return Challan",
        }
        party_lines = []
        if trf.party_name:
            party_lines.append(trf.party_name)
            if trf.contact_person:
                party_lines.append(f"Contact: {trf.contact_person}")
            if trf.party_address:
                party_lines.append(trf.party_address)
            if trf.party_gstin:
                party_lines.append(f"GSTIN: {trf.party_gstin}")
            if trf.party_phone:
                party_lines.append(f"Phone: {trf.party_phone}")
        else:
            party_lines.append(trf.to_branch.name if trf.to_branch else "Destination Warehouse")

        return build_document_pdf_response(
            doc_title=title_map.get(trf.transfer_type, "Stock Transfer Challan"),
            doc_number=trf.code,
            doc_date=str(trf.transfer_date or ""),
            status_label=trf.transfer_type,
            party_heading="External Company / Destination" if trf.party_name else "To Warehouse",
            party_lines=party_lines,
            meta_pairs=[
                ("Type", trf.transfer_type),
                ("From Warehouse", trf.from_branch.name if trf.from_branch else (trf.party_name or "-")),
                ("To Warehouse", trf.to_branch.name if trf.to_branch else (trf.party_name or "-")),
                ("Contact Person", trf.contact_person or "-"),
                ("Purpose / Reason", trf.loan_reason or "-"),
                ("Expected Return", str(trf.expected_return_date or "-")),
            ],
            columns=[
                ("#", 0.5, "right"),
                ("Item", 3.5, "left"),
                ("Qty", 1.0, "right"),
                ("Unit", 0.8, "left"),
                ("Declared Value", 1.4, "right"),
                ("Total Value", 1.5, "right"),
            ],
            line_rows=[[
                "1",
                f"{trf.item.name} ({trf.item.code})",
                f"{trf.quantity:.2f}",
                trf.item.uom.code if trf.item.uom else "Nos",
                fmt_inr_pdf(unit_val),
                fmt_inr_pdf(total_val),
            ]],
            totals_rows=[("Total Declared Value", fmt_inr_pdf(total_val), True)],
            filename=f"{trf.code}.pdf",
            notes=trf.notes or "Returnable stock transfer challan.",
            paper_size=paper,
        )

    def get_queryset(self):
        qs = super().get_queryset()
        item_param = self.request.query_params.get("item")
        status_param = self.request.query_params.get("status")
        from_b = self.request.query_params.get("from")
        to_b = self.request.query_params.get("to")
        if item_param and item_param != "all":
            parsed_item = safe_int_param(item_param)
            if parsed_item is not None and str(item_param).strip().isdigit():
                qs = qs.filter(Q(item__code__iexact=item_param) | Q(item_id=parsed_item))
            else:
                qs = qs.filter(item__code__iexact=item_param)
        if status_param and status_param != "all":
            qs = qs.filter(status=status_param)
        if from_b and from_b != "all":
            qs = qs.filter(Q(from_branch__code__iexact=from_b) | Q(from_branch__name__iexact=from_b))
        if to_b and to_b != "all":
            qs = qs.filter(Q(to_branch__code__iexact=to_b) | Q(to_branch__name__iexact=to_b))
        return qs

    @action(detail=False, methods=["get"], url_path="overdue-returns")
    def overdue_returns(self, request):
        from django.db.models import F

        today = timezone.localdate()
        qs = self.get_queryset().filter(
            transfer_type__in=["Loan Out", "Loan In"],
            expected_return_date__lte=today,
            returned_quantity__lt=F("quantity"),
        ).order_by("expected_return_date")
        return Response(self.get_serializer(qs, many=True).data)

    @action(detail=True, methods=["post"], url_path="record-return")
    def record_return(self, request, pk=None):
        """Record full or partial return of an external stock loan atomically."""
        from decimal import Decimal
        from django.db import transaction
        from django.core.exceptions import ValidationError as DjangoValidationError

        loan = self.get_object()
        if loan.transfer_type not in ("Loan Out", "Loan In"):
            return Response({"detail": "Only Loan Out / Loan In entries support returns."}, status=status.HTTP_400_BAD_REQUEST)

        remaining = (loan.quantity or Decimal("0")) - (loan.returned_quantity or Decimal("0"))
        if remaining <= Decimal("0"):
            return Response({"detail": "This loan is already fully returned."}, status=status.HTTP_400_BAD_REQUEST)

        raw_qty = request.data.get("quantity")
        qty = Decimal(str(raw_qty)) if raw_qty not in (None, "") else remaining
        if qty <= Decimal("0") or qty > remaining:
            return Response({"detail": f"Return quantity must be between 0.0001 and {remaining}."}, status=status.HTTP_400_BAD_REQUEST)

        notes = str(request.data.get("notes") or "").strip()
        try:
            with transaction.atomic():
                locked = StockTransfer.objects.select_for_update().get(pk=loan.pk)
                locked.returned_quantity = (locked.returned_quantity or Decimal("0")) + qty
                locked.save(update_fields=["returned_quantity", "updated_at"])

                direction = "IN" if locked.transfer_type == "Loan Out" else "OUT"
                branch = locked.from_branch if locked.transfer_type == "Loan Out" else locked.to_branch
                if branch:
                    record_stock_movement(
                        item=locked.item,
                        branch=branch,
                        movement_type="Loan Return",
                        direction=direction,
                        quantity=qty,
                        unit_cost=locked.unit_value or Decimal("0.00"),
                        reference_document=locked.code,
                        notes=f"Loan return for {locked.code} ({locked.party_name}). {notes}".strip(),
                        user=request.user,
                        check_duplicate=False,
                        allow_negative=False,
                    )
                return Response(self.get_serializer(locked).data, status=status.HTTP_200_OK)
        except DjangoValidationError as exc:
            return Response({"detail": str(exc.message if hasattr(exc, "message") else exc)}, status=status.HTTP_400_BAD_REQUEST)


class ProductAnalyticsView(APIView):
    """
    Calculates live product performance analytics across sales invoices,
    purchase bills, and production orders using constant-count grouped queries.
    """

    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Inventory"

    def get(self, request, *args, **kwargs):
        from apps.sales.models import SalesInvoiceLine
        from apps.purchases.models import PurchaseBillLine
        from apps.manufacturing.models import ProductionOrder

        items = list(Item.objects.select_related("category", "uom").all())
        now = timezone.now()

        # Aggregate each related table independently to avoid JOIN row multiplication
        # while eliminating N+1 queries per item.
        sales_by_item = {
            row["item_id"]: row
            for row in SalesInvoiceLine.objects.values("item_id").annotate(
                q=Sum("quantity"),
                r=Sum("taxable_amount"),
                freq=Count("invoice_id", distinct=True),
            )
        }
        purch_by_item = {
            row["item_id"]: row
            for row in PurchaseBillLine.objects.values("item_id").annotate(
                q=Sum("quantity"),
                c=Sum("taxable_amount"),
            )
        }
        prod_by_item = {
            row["product_id"]: row
            for row in ProductionOrder.objects.values("product_id").annotate(
                p=Sum("produced_quantity"),
            )
        }
        ws_by_item = {
            row["item_id"]: row
            for row in WarehouseStock.objects.values("item_id").annotate(
                s=Sum("quantity"),
                last_ws=Max("last_movement_at"),
            )
        }
        mov_by_item = {
            row["item_id"]: row["last_mov"]
            for row in StockMovement.objects.values("item_id").annotate(
                last_mov=Max("created_at"),
            )
        }

        results = []

        for item in items:
            s_row = sales_by_item.get(item.id) or {}
            sales_qty = float(s_row.get("q") or 0)
            sales_revenue = float(s_row.get("r") or 0)
            sales_freq = int(s_row.get("freq") or 0)

            p_row = purch_by_item.get(item.id) or {}
            purch_qty = float(p_row.get("q") or 0)
            purch_cost = float(p_row.get("c") or 0)

            pr_row = prod_by_item.get(item.id) or {}
            production_qty = float(pr_row.get("p") or 0)

            ws_row = ws_by_item.get(item.id) or {}
            current_stock = float(ws_row.get("s") or 0)

            last_mov_at = mov_by_item.get(item.id)
            last_ws_at = ws_row.get("last_ws")
            if last_mov_at:
                days_idle = (now - last_mov_at).days
            elif last_ws_at:
                days_idle = (now - last_ws_at).days
            elif item.created_at:
                days_idle = (now - item.created_at).days
            else:
                days_idle = 0

            unit_purchase = float(item.purchase_price or 0)
            unit_sell = float(item.selling_price or 0)

            cost = purch_cost if purch_cost > 0 else (sales_qty * unit_purchase)
            sell_value = sales_revenue if sales_revenue > 0 else (sales_qty * unit_sell)
            profit = sell_value - (sales_qty * unit_purchase)
            margin = (profit / sell_value * 100) if sell_value > 0 else 0.0

            results.append({
                "code": item.code,
                "name": item.name,
                "type": item.item_type,
                "category": item.category.name if item.category else "General",
                "unit": item.uom.code if item.uom else "Nos",
                "sales_qty": sales_qty,
                "sales_frequency": sales_freq,
                "purchase_qty": purch_qty,
                "production_qty": production_qty,
                "stock": current_stock,
                "purchase_price": unit_purchase,
                "selling_price": unit_sell,
                "cost": round(cost, 2),
                "sell_value": round(sell_value, 2),
                "profit": round(profit, 2),
                "margin": round(margin, 2),
                "days_idle": days_idle,
            })

        return Response(results)


class StockValuationView(APIView):
    """
    Live stock valuation report calculating on-hand quantities, standard costs,
    total asset valuation, and potential retail/selling value.
    """

    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Inventory"

    def get(self, request, *args, **kwargs):
        items = Item.objects.select_related("category", "uom").prefetch_related("warehouse_stocks").all()
        results = []
        total_valuation = 0.0
        by_type = {"Raw Material": 0.0, "Finished Good": 0.0, "Consumable": 0.0, "Service": 0.0}

        for item in items:
            stock = float(item.warehouse_stocks.aggregate(s=Sum("quantity"))["s"] or 0)
            if stock <= 0 and item.item_type != "Finished Good":
                continue

            purchase = float(item.purchase_price or 0)
            sell = float(item.selling_price or 0)
            val = stock * purchase
            selling_val = stock * sell

            total_valuation += val
            if item.item_type in by_type:
                by_type[item.item_type] += val

            results.append({
                "code": item.code,
                "name": item.name,
                "type": item.item_type,
                "category": item.category.name if item.category else "General",
                "unit": item.uom.code if item.uom else "Nos",
                "stock": stock,
                "avg_cost": purchase,
                "value": round(val, 2),
                "selling_value": round(selling_val, 2),
            })

        return Response({
            "total_value": round(total_valuation, 2),
            "by_type": by_type,
            "items": results,
        })


class CustomerReserveStockViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    Manages customer-owned extra/buffer stock stored in physical boxes/racks
    with atomic issue/return movements and box location tracking.
    """

    queryset = (
        CustomerReserveStock.objects.select_related(
            "customer", "item", "item__uom", "branch", "sales_order", "production_order"
        )
        .prefetch_related("movements")
        .all()
    )
    serializer_class = CustomerReserveStockSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Inventory"
    action_permissions_map = {
        "issue": "Edit",
        "return_units": "Edit",
        "update_location": "Edit",
    }
    export_title = "Customer Reserve Stock"
    export_filename = "customer_reserve_stock"
    export_headers = ["Code", "Customer", "Item", "Warehouse", "Box / Location", "Initial", "Issued", "Remaining", "Status"]

    def get_export_rows(self, queryset):
        from decimal import Decimal

        return [
            [
                r.code,
                r.customer.name if r.customer else "",
                f"{r.item.code} {r.item.name}" if r.item else "",
                r.branch.name if r.branch else "",
                r.storage_location,
                r.initial_quantity or Decimal("0"),
                r.issued_quantity or Decimal("0"),
                r.remaining_quantity or Decimal("0"),
                r.status,
            ]
            for r in queryset
        ]

    def get_queryset(self):
        qs = super().get_queryset()
        customer_id = safe_int_param(self.request.query_params.get("customer"))
        branch_id = safe_int_param(self.request.query_params.get("branch"))
        status_filter = self.request.query_params.get("status")
        q = self.request.query_params.get("q")
        if customer_id is not None:
            qs = qs.filter(customer_id=customer_id)
        if branch_id is not None:
            qs = qs.filter(branch_id=branch_id)
        if status_filter:
            qs = qs.filter(status=status_filter)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(storage_location__icontains=q)
                | Q(customer__name__icontains=q)
                | Q(item__name__icontains=q)
                | Q(item__code__icontains=q)
            )
        return qs

    @action(detail=True, methods=["post"], url_path="issue")
    def issue(self, request, pk=None):
        """Issue units out of a customer's stored reserve box."""
        from decimal import Decimal, InvalidOperation
        from django.db import transaction

        try:
            qty = Decimal(str(request.data.get("quantity") or "0"))
        except (InvalidOperation, ValueError, TypeError):
            qty = Decimal("0")
        if qty <= Decimal("0"):
            return Response({"error": "Quantity must be greater than zero."}, status=status.HTTP_400_BAD_REQUEST)

        handover_to = str(request.data.get("handover_to") or "").strip()
        reference = str(request.data.get("reference") or "").strip()
        notes = str(request.data.get("notes") or "").strip()

        with transaction.atomic():
            reserve = CustomerReserveStock.objects.select_for_update().get(pk=self.get_object().pk)
            if qty > reserve.remaining_quantity:
                return Response(
                    {"error": f"Only {reserve.remaining_quantity} remaining in {reserve.storage_location}."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            reserve.issued_quantity += qty
            reserve.remaining_quantity -= qty
            reserve.recompute_status()
            reserve.save(update_fields=["issued_quantity", "remaining_quantity", "status", "updated_at"])

            CustomerReserveMovement.objects.create(
                reserve=reserve,
                movement_type="Issue to Customer",
                quantity=qty,
                balance_after=reserve.remaining_quantity,
                handover_to=handover_to,
                reference=reference,
                notes=notes,
                created_by=request.user if request.user.is_authenticated else None,
                created_by_name=getattr(request.user, "name", "") or "System",
            )
        reserve.refresh_from_db()
        return Response(CustomerReserveStockSerializer(reserve).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="return-units")
    def return_units(self, request, pk=None):
        """Return unused units back into the customer's reserve box."""
        from decimal import Decimal, InvalidOperation
        from django.db import transaction

        try:
            qty = Decimal(str(request.data.get("quantity") or "0"))
        except (InvalidOperation, ValueError, TypeError):
            qty = Decimal("0")
        if qty <= Decimal("0"):
            return Response({"error": "Quantity must be greater than zero."}, status=status.HTTP_400_BAD_REQUEST)

        notes = str(request.data.get("notes") or "").strip()
        with transaction.atomic():
            reserve = CustomerReserveStock.objects.select_for_update().get(pk=self.get_object().pk)
            reserve.issued_quantity = max(Decimal("0.0000"), reserve.issued_quantity - qty)
            reserve.remaining_quantity += qty
            if reserve.remaining_quantity > reserve.initial_quantity:
                reserve.initial_quantity = reserve.remaining_quantity
            reserve.recompute_status()
            reserve.save(update_fields=["initial_quantity", "issued_quantity", "remaining_quantity", "status", "updated_at"])

            CustomerReserveMovement.objects.create(
                reserve=reserve,
                movement_type="Return to Box",
                quantity=qty,
                balance_after=reserve.remaining_quantity,
                notes=notes or f"Returned to {reserve.storage_location}",
                created_by=request.user if request.user.is_authenticated else None,
                created_by_name=getattr(request.user, "name", "") or "System",
            )
        reserve.refresh_from_db()
        return Response(CustomerReserveStockSerializer(reserve).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="update-location")
    def update_location(self, request, pk=None):
        """Update the physical box/rack location of a reserve stock batch."""
        reserve = self.get_object()
        new_loc = str(request.data.get("storage_location") or "").strip()
        if not new_loc:
            return Response({"error": "Storage box/rack location is required."}, status=status.HTTP_400_BAD_REQUEST)
        old_loc = reserve.storage_location
        reserve.storage_location = new_loc
        if "notes" in request.data:
            reserve.notes = str(request.data.get("notes") or "").strip()
        reserve.save(update_fields=["storage_location", "notes", "updated_at"])

        from apps.core.models import AuditLog
        try:
            AuditLog.objects.create(
                user=request.user if request.user.is_authenticated else None,
                user_name=getattr(request.user, "name", "System"),
                action="Relocate Reserve Stock",
                module="Inventory",
                record=reserve.code,
                description=f"Moved {reserve.code} from '{old_loc}' to '{new_loc}'.",
            )
        except Exception:
            pass

        return Response(CustomerReserveStockSerializer(reserve).data, status=status.HTTP_200_OK)

