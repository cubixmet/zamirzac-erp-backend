"""
Root URL Configuration for Zamirzac Solutions ERP.
"""

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

from apps.parties.views import GstinLookupView

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/gst-lookup/", GstinLookupView.as_view(), name="api-gst-lookup"),
    path("api/v1/gst-lookup/", GstinLookupView.as_view(), name="api-v1-gst-lookup"),
    path("api/v1/", include("apps.core.urls")),
    path("api/v1/parties/", include("apps.parties.urls")),
    path("api/v1/catalog/", include("apps.catalog.urls")),
    path("api/v1/purchases/", include("apps.purchases.urls")),
    path("api/v1/sales/", include("apps.sales.urls")),
    path("api/v1/manufacturing/", include("apps.manufacturing.urls")),
    path("api/v1/finance/", include("apps.finance.urls")),
    path("api/v1/hr/", include("apps.hr.urls")),
    path("api/v1/communication/", include("apps.communication.urls")),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

