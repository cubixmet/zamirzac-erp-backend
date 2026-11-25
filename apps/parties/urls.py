"""URL routes for parties application."""

from rest_framework.routers import DefaultRouter
from apps.parties.views import (
    CustomerViewSet,
    SupplierBankAccountViewSet,
    SupplierViewSet,
    TransporterViewSet,
)

router = DefaultRouter()
router.register(r"customers", CustomerViewSet, basename="customer")
router.register(r"suppliers", SupplierViewSet, basename="supplier")
router.register(
    r"supplier-bank-accounts",
    SupplierBankAccountViewSet,
    basename="supplier-bank-account",
)
router.register(r"transporters", TransporterViewSet, basename="transporter")

urlpatterns = router.urls
