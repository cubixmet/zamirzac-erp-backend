"""
Tests for RBAC permission checks, module permission gates, and system role preservation.
"""

import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient
from apps.core.models import Branch, Role, User


@pytest.mark.django_db
class TestRBACPermissions:
    """Test suite verifying declarative module permissions."""

    @pytest.fixture(autouse=True)
    def setup_roles_and_users(self):
        self.api_client = APIClient()

        # Viewer role has only View permission on Settings
        self.viewer_role = Role.objects.create(
            name="Viewer",
            matrix={
                "Settings": {
                    "View": True,
                    "Create": False,
                    "Edit": False,
                    "Delete": False,
                }
            },
        )
        self.viewer_user = User.objects.create_user(
            email="viewer@zamirzac.com",
            name="Viewer User",
            password="Password123!",
            role=self.viewer_role,
        )

        # Editor role has View and Create permissions on Settings
        self.editor_role = Role.objects.create(
            name="Settings Manager",
            matrix={
                "Settings": {"View": True, "Create": True, "Edit": True, "Delete": True}
            },
        )
        self.editor_user = User.objects.create_user(
            email="editor@zamirzac.com",
            name="Editor User",
            password="Password123!",
            role=self.editor_role,
        )

        # System role
        self.admin_role = Role.objects.create(
            name="Super Admin Role",
            is_system=True,
            matrix={
                "Settings": {"View": True, "Create": True, "Edit": True, "Delete": True}
            },
        )

        self.branch_list_url = reverse("branch-list")
        self.role_detail_url = reverse("role-detail", kwargs={"pk": self.admin_role.pk})

    def test_viewer_can_list_branches(self):
        """User with View permission can list branches."""
        Branch.objects.create(code="KL-HQ", name="Calicut HQ")
        self.api_client.force_authenticate(user=self.viewer_user)

        response = self.api_client.get(self.branch_list_url)
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["count"] == 1

    def test_viewer_cannot_create_branch(self):
        """User with only View permission is blocked from creating branches (HTTP 403)."""
        self.api_client.force_authenticate(user=self.viewer_user)

        response = self.api_client.post(
            self.branch_list_url,
            {"code": "KL-DEPOT", "name": "Kozhikode Depot"},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        data = response.json()
        assert data["success"] is False
        assert data["error"]["code"] == "PERMISSION_DENIED"

    def test_editor_can_create_branch(self):
        """User with Create permission can successfully create a branch."""
        self.api_client.force_authenticate(user=self.editor_user)

        response = self.api_client.post(
            self.branch_list_url,
            {"code": "KL-DEPOT", "name": "Kozhikode Depot"},
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert Branch.objects.filter(code="KL-DEPOT").exists()

    def test_system_role_cannot_be_deleted(self):
        """System-defined roles cannot be deleted via API."""
        self.api_client.force_authenticate(user=self.editor_user)

        response = self.api_client.delete(self.role_detail_url)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "System-defined roles cannot be deleted" in str(data)

    def test_editor_can_create_and_manage_users(self):
        """Editor can list, create user with role name, and toggle status."""
        self.api_client.force_authenticate(user=self.editor_user)

        # 1. Create user with role name resolution
        user_payload = {
            "name": "Keerthana Nair",
            "email": "keerthana.nair@zamirzac.com",
            "phone": "+91 9988776655",
            "role": "Settings Manager",
            "department": "Engineering",
            "status": "Active",
        }
        res_create = self.api_client.post("/api/v1/users/", user_payload, format="json")
        assert res_create.status_code == status.HTTP_201_CREATED
        new_user_id = res_create.data["id"]
        assert res_create.data["role"] == self.editor_role.id

        # 2. Toggle status to Inactive
        res_patch = self.api_client.patch(f"/api/v1/users/{new_user_id}/", {"status": "Inactive"}, format="json")
        assert res_patch.status_code == status.HTTP_200_OK
        assert res_patch.data["status"] == "Inactive"

    def test_viewer_blocked_from_modifying_users(self):
        """Viewer without Create/Edit permissions cannot create or modify users."""
        self.api_client.force_authenticate(user=self.viewer_user)

        res_post = self.api_client.post("/api/v1/users/", {"name": "Blocked", "email": "blocked@zamirzac.com"}, format="json")
        assert res_post.status_code == status.HTTP_403_FORBIDDEN

    def test_company_profile_settings_get_and_patch(self):
        """Company profile can be retrieved and updated with Settings permissions."""
        self.api_client.force_authenticate(user=self.editor_user)

        # GET company
        res_get = self.api_client.get("/api/v1/company/")
        assert res_get.status_code == status.HTTP_200_OK
        assert "name" in res_get.data

        # PATCH company
        res_patch = self.api_client.patch(
            "/api/v1/company/",
            {"phone": "+91 88916 99999", "city": "Calicut"},
            format="json",
        )
        assert res_patch.status_code == status.HTTP_200_OK
        assert res_patch.data["phone"] == "+91 88916 99999"
        assert res_patch.data["city"] == "Calicut"

    def test_has_erp_module_permission_denies_by_default_when_module_unset(self):
        """Views using HasERPModulePermission without erp_module(s) must fail closed."""
        from types import SimpleNamespace
        from rest_framework.test import APIRequestFactory
        from apps.common.permissions import HasERPModulePermission

        perm = HasERPModulePermission()
        factory = APIRequestFactory()
        request = factory.get("/api/v1/dummy/")
        request.user = self.editor_user
        view_without_module = SimpleNamespace(action="list")
        assert perm.has_permission(request, view_without_module) is False

    def test_all_views_using_has_erp_module_permission_declare_modules(self):
        """Guard test: every URL-routed view with HasERPModulePermission must declare erp_module or erp_modules."""
        from django.urls import URLPattern, URLResolver, get_resolver
        from apps.common.permissions import HasERPModulePermission

        def iter_views(patterns):
            for entry in patterns:
                if isinstance(entry, URLResolver):
                    yield from iter_views(entry.url_patterns)
                elif isinstance(entry, URLPattern):
                    view_cls = getattr(entry.callback, "cls", None) or getattr(
                        entry.callback, "view_class", None
                    )
                    if view_cls is not None:
                        yield entry.pattern.regex.pattern, view_cls

        missing = []
        seen = set()
        for pattern, view_cls in iter_views(get_resolver().url_patterns):
            if view_cls in seen:
                continue
            seen.add(view_cls)
            perm_classes = getattr(view_cls, "permission_classes", ()) or ()
            if HasERPModulePermission in perm_classes:
                module = getattr(view_cls, "erp_module", None)
                modules = getattr(view_cls, "erp_modules", None)
                if not module and not modules:
                    missing.append(f"{view_cls.__module__}.{view_cls.__name__} ({pattern})")

        assert missing == [], f"Views missing erp_module/erp_modules: {missing}"

