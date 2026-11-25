"""
API views for Category, Unit of Measure, Item, and Bill of Materials (BOM).
Conforms strictly to frontend contracts in src/data/ops.ts.
"""

from django.db.models import Prefetch, Q
from rest_framework import viewsets
from rest_framework.permissions import IsAuthenticated

from apps.catalog.models import (
    BillOfMaterials,
    BOMLine,
    Category,
    Item,
    StockMovement,
    UnitOfMeasure,
    WarehouseStock,
)
from apps.catalog.serializers import (
    BillOfMaterialsSerializer,
    CategorySerializer,
    ItemSerializer,
    StockMovementCreateSerializer,
    StockMovementSerializer,
    UnitOfMeasureSerializer,
    WarehouseStockSerializer,
)
from apps.common.permissions import HasERPModulePermission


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


class UnitOfMeasureViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for managing units of measure (UOM).
    Requires Inventory module permissions.
    """

    queryset = UnitOfMeasure.objects.all()
    serializer_class = UnitOfMeasureSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Inventory"


class ItemViewSet(viewsets.ModelViewSet):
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
            qs = qs.filter(category_id=category_id)
        if status_filter:
            qs = qs.filter(status=status_filter)
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(code__icontains=q))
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
            qs = qs.filter(finished_good_id=finished_good_id)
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
            if str(branch_param).isdigit():
                qs = qs.filter(branch_id=branch_param)
            else:
                qs = qs.filter(
                    Q(branch__code__iexact=branch_param) | Q(branch__name__iexact=branch_param)
                )

        if item_param and item_param != "all":
            if str(item_param).isdigit():
                qs = qs.filter(item_id=item_param)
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


class StockMovementViewSet(viewsets.ModelViewSet):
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
            if str(branch_param).isdigit():
                qs = qs.filter(branch_id=branch_param)
            else:
                qs = qs.filter(
                    Q(branch__code__iexact=branch_param) | Q(branch__name__iexact=branch_param)
                )

        if item_param and item_param != "all":
            if str(item_param).isdigit():
                qs = qs.filter(item_id=item_param)
            else:
                qs = qs.filter(item__code__iexact=item_param)

        if movement_type and movement_type != "all":
            qs = qs.filter(movement_type=movement_type)

        if direction:
            qs = qs.filter(direction=direction.upper())

        if ref_doc:
            qs = qs.filter(reference_document__icontains=ref_doc)

        if date_from:
            qs = qs.filter(created_at__date__gte=date_from)

        if date_to:
            qs = qs.filter(created_at__date__lte=date_to)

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
        from rest_framework.response import Response
        return Response(output_serializer.data, status=status.HTTP_201_CREATED)


class StockTransferViewSet(viewsets.ModelViewSet):
    """
    ViewSet for inter-warehouse stock transfers.
    Atomic ledger postings are coordinated on create.
    """

    from apps.catalog.models import StockTransfer
    from apps.catalog.serializers import StockTransferSerializer

    queryset = StockTransfer.objects.select_related("item", "from_branch", "to_branch", "created_by").all()
    serializer_class = StockTransferSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Inventory"

    def get_queryset(self):
        qs = super().get_queryset()
        item_param = self.request.query_params.get("item")
        status_param = self.request.query_params.get("status")
        from_b = self.request.query_params.get("from")
        to_b = self.request.query_params.get("to")
        if item_param and item_param != "all":
            qs = qs.filter(Q(item__code__iexact=item_param) | Q(item__id=item_param if str(item_param).isdigit() else 0))
        if status_param and status_param != "all":
            qs = qs.filter(status=status_param)
        if from_b and from_b != "all":
            qs = qs.filter(Q(from_branch__code__iexact=from_b) | Q(from_branch__name__iexact=from_b))
        if to_b and to_b != "all":
            qs = qs.filter(Q(to_branch__code__iexact=to_b) | Q(to_branch__name__iexact=to_b))
        return qs


from rest_framework.views import APIView
from rest_framework.response import Response
from django.db.models import Sum
from django.utils import timezone


class ProductAnalyticsView(APIView):
    """
    Calculates live product performance analytics across sales invoices,
    purchase bills, and production orders.
    """

    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Inventory"

    def get(self, request, *args, **kwargs):
        from apps.sales.models import SalesInvoiceLine
        from apps.purchases.models import PurchaseBillLine
        from apps.manufacturing.models import ProductionOrder

        items = Item.objects.select_related("category", "uom").prefetch_related("warehouse_stocks").all()
        now = timezone.now()
        results = []

        for item in items:
            # Sales stats
            sales_lines = SalesInvoiceLine.objects.filter(item=item)
            sales_qty = float(sales_lines.aggregate(q=Sum("quantity"))["q"] or 0)
            sales_revenue = float(sales_lines.aggregate(r=Sum("taxable_amount"))["r"] or 0)
            sales_freq = sales_lines.values("invoice_id").distinct().count()

            # Purchase stats
            purch_lines = PurchaseBillLine.objects.filter(item=item)
            purch_qty = float(purch_lines.aggregate(q=Sum("quantity"))["q"] or 0)
            purch_cost = float(purch_lines.aggregate(c=Sum("taxable_amount"))["c"] or 0)

            # Production stats
            prod_orders = ProductionOrder.objects.filter(product=item)
            production_qty = float(prod_orders.aggregate(p=Sum("produced_quantity"))["p"] or 0)

            # Stock stats
            current_stock = float(item.warehouse_stocks.aggregate(s=Sum("quantity"))["s"] or 0)
            mov = StockMovement.objects.filter(item=item).order_by("-created_at").first()
            latest_mov = item.warehouse_stocks.filter(last_movement_at__isnull=False).order_by("-last_movement_at").first()
            if mov and mov.created_at:
                days_idle = (now - mov.created_at).days
            elif latest_mov and latest_mov.last_movement_at:
                days_idle = (now - latest_mov.last_movement_at).days
            elif item.created_at:
                days_idle = (now - item.created_at).days
            else:
                days_idle = 0

            unit_purchase = float(item.purchase_price or 0)
            unit_sell = float(item.selling_price or 0)

            # Financial metrics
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

