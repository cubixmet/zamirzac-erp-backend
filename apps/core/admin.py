"""
Django Admin configuration for Core ERP models (User, Role, Branch, Company, AuditLog).
"""

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from apps.core.models import AuditLog, Branch, Company, Role, SystemSetting, User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = ("email", "name", "role", "branch", "status", "is_staff", "is_superuser", "created_at")
    list_filter = ("status", "is_staff", "is_superuser", "role", "branch")
    search_fields = ("email", "name")
    ordering = ("email",)
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Personal info", {"fields": ("name", "role", "branch", "status")}),
        ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")}),
        ("Important dates", {"fields": ("last_login", "created_at", "updated_at")}),
    )
    readonly_fields = ("created_at", "updated_at", "last_login")
    add_fieldsets = (
        (None, {
            "classes": ("wide",),
            "fields": ("email", "name", "password", "role", "branch", "status", "is_staff", "is_superuser"),
        }),
    )


@admin.register(Role)
class RoleAdmin(admin.ModelAdmin):
    list_display = ("name", "description", "is_system", "created_at")
    list_filter = ("is_system",)
    search_fields = ("name", "description")


@admin.register(Branch)
class BranchAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "branch_type", "city", "state", "geofence_radius_meters", "is_active")
    list_filter = ("branch_type", "is_active", "city")
    search_fields = ("code", "name", "city")


@admin.register(Company)
class CompanyAdmin(admin.ModelAdmin):
    list_display = ("name", "legal_name", "gstin", "phone", "email", "city", "state", "currency")

    def has_add_permission(self, request):
        # Singleton: allow add only if no record exists
        return not Company.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SystemSetting)
class SystemSettingAdmin(admin.ModelAdmin):
    list_display = ("section", "updated_at")
    search_fields = ("section",)


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("timestamp", "user_name", "action", "module", "record", "ip_address")
    list_filter = ("module", "action", "timestamp")
    search_fields = ("user_name", "record", "description", "action")
    readonly_fields = ("user", "user_name", "action", "module", "record", "timestamp", "ip_address", "device", "description")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
