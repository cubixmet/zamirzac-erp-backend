"""URL routes for purchases application."""

from rest_framework.routers import DefaultRouter

from apps.purchases.views import (
    PurchaseBillViewSet,
    PurchaseOrderViewSet,
    PurchaseReturnViewSet,
)

router = DefaultRouter()
router.register(r"orders", PurchaseOrderViewSet, basename="purchase-order")
router.register(r"bills", PurchaseBillViewSet, basename="purchase-bill")
router.register(r"returns", PurchaseReturnViewSet, basename="purchase-return")

urlpatterns = router.urls
