"""URL routes for catalog application."""

from django.urls import path
from rest_framework.routers import DefaultRouter

from apps.catalog.views import (
    BillOfMaterialsViewSet,
    CategoryViewSet,
    CustomerReserveStockViewSet,
    ItemViewSet,
    ProductAnalyticsView,
    StockMovementViewSet,
    StockTransferViewSet,
    StockValuationView,
    UnitOfMeasureViewSet,
    WarehouseStockViewSet,
)

router = DefaultRouter()
router.register(r"categories", CategoryViewSet, basename="category")
router.register(r"uoms", UnitOfMeasureViewSet, basename="uom")
router.register(r"items", ItemViewSet, basename="item")
router.register(r"boms", BillOfMaterialsViewSet, basename="bom")
router.register(r"stock", WarehouseStockViewSet, basename="warehouse-stock")
router.register(r"movements", StockMovementViewSet, basename="stock-movement")
router.register(r"transfers", StockTransferViewSet, basename="stock-transfer")
router.register(r"reserve-stock", CustomerReserveStockViewSet, basename="customer-reserve-stock")

urlpatterns = [
    path("analytics/", ProductAnalyticsView.as_view(), name="product-analytics"),
    path("valuation/", StockValuationView.as_view(), name="stock-valuation"),
] + router.urls
