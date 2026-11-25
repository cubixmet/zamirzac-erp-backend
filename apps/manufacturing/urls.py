"""
URL routing for Manufacturing application.
Mounts routes under /api/v1/manufacturing/.
"""

from rest_framework.routers import DefaultRouter

from apps.manufacturing.views import ProductionOrderViewSet

router = DefaultRouter()
router.register(r"orders", ProductionOrderViewSet, basename="production-order")

urlpatterns = router.urls
