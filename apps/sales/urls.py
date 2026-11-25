"""URL routes for sales application."""

from rest_framework.routers import DefaultRouter

from apps.sales.views import (
    CreditNoteViewSet,
    CustomerPaymentViewSet,
    LeadViewSet,
    QuotationViewSet,
    SalesAttachmentViewSet,
    SalesFollowUpViewSet,
    SalesInvoiceViewSet,
    SalesOrderViewSet,
    SalesReturnViewSet,
)

router = DefaultRouter()
router.register(r"leads", LeadViewSet, basename="lead")
router.register(r"follow-ups", SalesFollowUpViewSet, basename="sales-follow-up")
router.register(r"quotations", QuotationViewSet, basename="quotation")
router.register(r"orders", SalesOrderViewSet, basename="sales-order")
router.register(r"invoices", SalesInvoiceViewSet, basename="sales-invoice")
router.register(r"returns", SalesReturnViewSet, basename="sales-return")
router.register(r"payments", CustomerPaymentViewSet, basename="sales-payment")
router.register(r"credit-notes", CreditNoteViewSet, basename="sales-credit-note")
router.register(r"attachments", SalesAttachmentViewSet, basename="sales-attachment")

urlpatterns = router.urls

