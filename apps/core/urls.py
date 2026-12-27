"""URL routes for core application."""

from django.urls import include, path
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView

from apps.core.serializers import CustomTokenRefreshSerializer
from apps.core.views import (
    AuditLogViewSet,
    BranchViewSet,
    ChangePasswordView,
    CompanyView,
    CustomTokenObtainPairView,
    DashboardSummaryView,
    EnterNonGstModeView,
    ExitNonGstModeView,
    ForgotPasswordView,
    HealthCheckView,
    LogoutView,
    MagicLoginView,
    NotificationViewSet,
    OrderTrackerStatusUpdateView,
    OrderTrackerView,
    ResetPasswordConfirmView,
    RoleViewSet,
    SystemSettingViewSet,
    TabularExportView,
    UserMeView,
    UserViewSet,
    CompanyDocumentViewSet,
)


class CustomTokenRefreshView(TokenRefreshView):
    serializer_class = CustomTokenRefreshSerializer

router = DefaultRouter()
router.register(r"users", UserViewSet, basename="user")
router.register(r"roles", RoleViewSet, basename="role")
router.register(r"branches", BranchViewSet, basename="branch")
router.register(r"activity", AuditLogViewSet, basename="activity")
router.register(r"notifications", NotificationViewSet, basename="notification")
router.register(r"settings", SystemSettingViewSet, basename="system-setting")
router.register(r"documents", CompanyDocumentViewSet, basename="company-document")

urlpatterns = [
    # Authentication endpoints
    path("auth/login/", CustomTokenObtainPairView.as_view(), name="token_obtain_pair"),
    path("auth/logout/", LogoutView.as_view(), name="logout"),
    path("auth/magic-login/", MagicLoginView.as_view(), name="magic_login"),
    path("auth/refresh/", CustomTokenRefreshView.as_view(), name="token_refresh"),
    path("auth/me/", UserMeView.as_view(), name="user_me"),
    path("auth/change-password/", ChangePasswordView.as_view(), name="change_password"),
    path("auth/forgot-password/", ForgotPasswordView.as_view(), name="forgot_password"),
    path("auth/reset-password/", ResetPasswordConfirmView.as_view(), name="reset_password_confirm"),
    path("auth/enter-non-gst/", EnterNonGstModeView.as_view(), name="enter_non_gst"),
    path("auth/exit-non-gst/", ExitNonGstModeView.as_view(), name="exit_non_gst"),
    # Dashboard summary endpoint
    path("dashboard/summary/", DashboardSummaryView.as_view(), name="dashboard_summary"),
    path("dashboard/order-tracker/", OrderTrackerView.as_view(), name="order_tracker"),
    path("dashboard/order-tracker/update-status/", OrderTrackerStatusUpdateView.as_view(), name="order_tracker_update"),
    # Company configuration
    path("company/", CompanyView.as_view(), name="company_profile"),
    # Shared tabular report exporter
    path("exports/tabular/", TabularExportView.as_view(), name="tabular_export"),
    # System Health Check
    path("health/", HealthCheckView.as_view(), name="health_check"),
    # Router endpoints (Users, Roles, Branches)
    path("", include(router.urls)),
]

