"""URL routes for parties application."""

from django.urls import path
from rest_framework.routers import DefaultRouter
from apps.parties.views import (
    CustomerGroupViewSet,
    CustomerViewSet,
    GstinLookupView,
    SupplierBankAccountViewSet,
    SupplierViewSet,
    TransporterViewSet,
)

router = DefaultRouter()
router.register(r"customers", CustomerViewSet, basename="customer")
router.register(r"customer-groups", CustomerGroupViewSet, basename="customer-group")
router.register(r"suppliers", SupplierViewSet, basename="supplier")
router.register(
    r"supplier-bank-accounts",
    SupplierBankAccountViewSet,
    basename="supplier-bank-account",
)
router.register(r"transporters", TransporterViewSet, basename="transporter")

urlpatterns = [
    path("gstin-lookup/", GstinLookupView.as_view(), name="gstin-lookup"),
    *router.urls,
]
