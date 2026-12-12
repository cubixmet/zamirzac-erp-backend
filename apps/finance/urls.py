"""
URL routing for Finance application.
Step 1: Core Financial Infrastructure + Audit Remediation.
Step 2: General Ledger Double-Entry Engine.
Mounts routes under /api/v1/finance/.
"""

from django.urls import path
from rest_framework.routers import DefaultRouter

from apps.finance.views import (
    AccountViewSet,
    AccountingPeriodViewSet,
    BankAccountViewSet,
    CashAccountViewSet,
    FiscalYearViewSet,
    GstrExportView,
    GstrSendEmailView,
    JournalEntryViewSet,
    PaymentBatchViewSet,
    SystemReconciliationView,
)

router = DefaultRouter()
router.register(r"fiscal-years", FiscalYearViewSet, basename="fiscal-year")
router.register(r"periods", AccountingPeriodViewSet, basename="accounting-period")
router.register(r"accounts", AccountViewSet, basename="account")
router.register(r"bank-accounts", BankAccountViewSet, basename="bank-account")
router.register(r"cash-accounts", CashAccountViewSet, basename="cash-account")
router.register(r"journal-entries", JournalEntryViewSet, basename="journal-entry")
router.register(r"payment-batches", PaymentBatchViewSet, basename="payment-batch")

urlpatterns = [
    path("system-reconciliation/", SystemReconciliationView.as_view(), name="system_reconciliation"),
    path("gstr/export/", GstrExportView.as_view(), name="gstr_export"),
    path("gstr/send-email/", GstrSendEmailView.as_view(), name="gstr_send_email"),
] + router.urls
