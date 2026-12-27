"""
API views for Manufacturing application.
Provides CRUD and lifecycle actions for Production Orders.
Requires Manufacturing module permissions.
"""

from django.db import transaction
from django.db.models import Q
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.common.exports import TabularExportMixin
from apps.common.permissions import HasERPModulePermission
from apps.manufacturing.models import ProductionOrder
from apps.manufacturing.serializers import (
    CompleteProductionOrderSerializer,
    ProductionOrderSerializer,
)


class ProductionOrderViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Production Orders.
    Manages manufacturing lifecycle: Draft -> Planned -> In Production -> Completed / Cancelled.
    Requires Manufacturing module permissions.
    """

    queryset = (
        ProductionOrder.objects.select_related(
            "product",
            "product__uom",
            "bom",
            "branch",
            "customer",
            "sales_order",
            "assigned_to",
        )
        .prefetch_related("lines__item", "lines__item__uom", "handover_entries")
        .all()
    )
    serializer_class = ProductionOrderSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Manufacturing"
    action_permissions_map = {
        "complete": "Edit",
    }
    export_title = "Production Orders"
    export_filename = "production_orders"
    export_headers = ["Code", "Batch No", "Order Date", "Product", "Planned Qty", "Produced Qty", "Wastage Qty", "Status"]
    export_landscape = True

    def get_export_rows(self, queryset):
        from decimal import Decimal

        return [
            [
                po.code,
                po.batch_number or "",
                po.order_date,
                po.product.name if po.product else "",
                po.planned_quantity or Decimal("0.00"),
                po.produced_quantity or Decimal("0.00"),
                po.wastage_quantity or Decimal("0.00"),
                po.status,
            ]
            for po in queryset
        ]

    def get_queryset(self):
        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        status_in = self.request.query_params.get("status__in")
        product_id = self.request.query_params.get("product")
        customer_id = self.request.query_params.get("customer")
        q = self.request.query_params.get("q")

        if status_filter:
            qs = qs.filter(status=status_filter)
        elif status_in:
            statuses = [s.strip() for s in status_in.split(",") if s.strip()]
            if statuses:
                qs = qs.filter(status__in=statuses)
        if product_id:
            qs = qs.filter(product_id=product_id)
        if customer_id:
            qs = qs.filter(customer_id=customer_id)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(batch_number__icontains=q)
                | Q(product__name__icontains=q)
                | Q(product__code__icontains=q)
                | Q(customer__name__icontains=q)
                | Q(purpose_notes__icontains=q)
            )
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
            raise NotFound(f"Production order '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.status in ("In Production", "Completed"):
            return Response(
                {
                    "error": {
                        "message": f"Cannot delete production order '{instance.code}' because it is '{instance.status}'."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="complete")
    def complete(self, request, pk=None):
        """
        Completes an in-production order, recording actual finished goods produced,
        wastage, and actual component consumptions.
        Enforces transactional concurrency row locking.
        """
        instance = self.get_object()
        serializer = CompleteProductionOrderSerializer(
            data=request.data,
            context={"order": instance},
        )
        serializer.is_valid(raise_exception=True)

        data = serializer.validated_data
        produced = data["produced_quantity"]
        wastage = data["wastage_quantity"]
        consumptions = data.get("consumptions", [])

        with transaction.atomic():
            # Lock order for safe concurrent completion
            order = (
                ProductionOrder.objects.select_for_update()
                .prefetch_related("lines__item")
                .get(pk=instance.pk)
            )

            if order.status != "In Production":
                return Response(
                    {
                        "success": False,
                        "error": {
                            "code": "INVALID_STATE",
                            "message": f"Order {order.code} is in '{order.status}' state and cannot be completed.",
                        },
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Record actual component consumption if provided
            if consumptions:
                lines_by_item = {line.item_id: line for line in order.lines.all()}  # type: ignore[attr-defined]
                for comp in consumptions:
                    item_id = comp["item"].pk
                    if item_id not in lines_by_item:
                        return Response(
                            {
                                "success": False,
                                "error": {
                                    "code": "INVALID_COMPONENT",
                                    "message": f"Item '{comp['item'].code}' is not an allocated component for order {order.code}.",
                                },
                            },
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    line = lines_by_item[item_id]
                    line.actual_quantity = comp["actual_quantity"]
                    line.save(update_fields=["actual_quantity"])

            order.produced_quantity = produced
            order.wastage_quantity = wastage
            order.status = "Completed"
            order.save(
                update_fields=[
                    "produced_quantity",
                    "wastage_quantity",
                    "status",
                    "updated_at",
                ]
            )

            # --- POST ATOMIC STOCK MOVEMENTS & UPDATE WAREHOUSE STOCK ---
            from apps.catalog.services import record_stock_movement
            from apps.core.models import Branch
            from decimal import Decimal

            branch = order.branch or getattr(request.user, "branch", None) or Branch.objects.first()
            if branch:
                # 1. Post OUT movement for each consumed raw material
                for line in order.lines.all():
                    qty_to_consume = line.actual_quantity if line.actual_quantity and line.actual_quantity > 0 else line.planned_quantity
                    if qty_to_consume and qty_to_consume > 0:
                        try:
                            record_stock_movement(
                                item=line.item,
                                branch=branch,
                                movement_type="Production Issue",
                                direction="OUT",
                                quantity=Decimal(str(qty_to_consume)),
                                unit_cost=line.item.purchase_price or Decimal("0.00"),
                                reference_document=f"{order.code}-OUT-{line.item.code}",
                                notes=f"Component consumed for PRD order {order.code} (Batch {order.batch_number})",
                                user=request.user if request.user.is_authenticated else None,
                                check_duplicate=True,
                                allow_negative=True,
                            )
                        except Exception:
                            pass

                # 2. Post IN movement for finished goods produced
                if produced > 0:
                    try:
                        record_stock_movement(
                            item=order.product,
                            branch=branch,
                            movement_type="Production Receipt",
                            direction="IN",
                            quantity=Decimal(str(produced)),
                            unit_cost=order.product.purchase_price or Decimal("0.00"),
                            reference_document=f"{order.code}-IN",
                            notes=f"Finished goods produced from PRD batch {order.batch_number} (Wastage: {wastage})",
                            user=request.user if request.user.is_authenticated else None,
                            check_duplicate=True,
                            allow_negative=False,
                        )
                    except Exception:
                        pass

            # 3. Auto-sync linked Sales Order -> Ready to dispatch
            if order.sales_order and order.sales_order.status in ("Confirmed", "In production"):
                so = order.sales_order
                so.status = "Ready to dispatch"
                so.save(update_fields=["status", "updated_at"])
                try:
                    from apps.core.models import OrderHandoverNote

                    OrderHandoverNote.objects.create(
                        sales_order=so,
                        production_order=order,
                        stage="Production",
                        note_html=f"<p>Production batch <strong>{order.code}</strong> completed ({produced} produced, {wastage} wastage). Order moved to <strong>Ready to dispatch</strong>.</p>",
                        author=request.user if request.user.is_authenticated else None,
                        author_name=getattr(request.user, "name", "") or "System",
                    )
                except Exception:
                    pass

            # 4. Optional excess buffer -> Customer Reserve Stock Box
            reserve_qty = data.get("reserve_excess_quantity") or Decimal("0.0000")
            reserve_loc = (data.get("reserve_storage_location") or "").strip()
            reserve_cust = order.customer or (order.sales_order.customer if order.sales_order else None)
            if reserve_qty > Decimal("0.0000") and reserve_cust and reserve_loc and branch:
                from apps.catalog.models import CustomerReserveMovement, CustomerReserveStock
                from apps.finance.models import FinanceSequence

                res_code = FinanceSequence.next_code("RES")
                res_obj = CustomerReserveStock.objects.create(
                    code=res_code,
                    customer=reserve_cust,
                    item=order.product,
                    branch=branch,
                    sales_order=order.sales_order,
                    production_order=order,
                    storage_location=reserve_loc,
                    initial_quantity=reserve_qty,
                    issued_quantity=Decimal("0.0000"),
                    remaining_quantity=reserve_qty,
                    status="Stored",
                    notes=(data.get("reserve_notes") or f"Excess buffer stored from {order.code}").strip(),
                )
                CustomerReserveMovement.objects.create(
                    reserve=res_obj,
                    movement_type="Store In",
                    quantity=reserve_qty,
                    balance_after=reserve_qty,
                    reference=order.code,
                    notes=f"Stored excess output at {reserve_loc}",
                    created_by=request.user if request.user.is_authenticated else None,
                    created_by_name=getattr(request.user, "name", "") or "System",
                )

            output_serializer = ProductionOrderSerializer(order)
            return Response(output_serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get", "post"], url_path="handover-notes")
    def handover_notes(self, request, pk=None):
        """View or append rich-text design/production handover notes for this Production Order."""
        from apps.core.views import handle_order_handover_request

        order = self.get_object()
        return handle_order_handover_request(request, production_order=order)
