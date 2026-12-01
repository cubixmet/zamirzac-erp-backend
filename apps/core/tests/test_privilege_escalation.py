"""Tests for privilege and role-permission escalation guards on UserViewSet and RoleViewSet."""

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import Role, User


@pytest.mark.django_db
class TestPrivilegeEscalationGuards:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.client = APIClient()
        self.system_admin_role = Role.objects.create(
            name="Administrator",
            is_system=True,
            matrix={
                "Settings": {"View": True, "Create": True, "Edit": True, "Delete": True},
                "Accounting": {"View": True, "Create": True, "Edit": True, "Delete": True, "Approve": True},
                "Sales": {"View": True, "Create": True},
            },
        )
        self.settings_manager_role = Role.objects.create(
            name="Settings Manager",
            is_system=False,
            matrix={
                "Settings": {"View": True, "Create": True, "Edit": True, "Delete": True},
                "Sales": {"View": True},
            },
        )
        self.higher_role = Role.objects.create(
            name="Finance & Settings",
            is_system=False,
            matrix={
                "Settings": {"View": True},
                "Accounting": {"View": True, "Approve": True},
            },
        )
        self.subset_role = Role.objects.create(
            name="Sales Viewer",
            is_system=False,
            matrix={"Sales": {"View": True}},
        )

        self.superuser = User.objects.create_superuser(
            email="super.priv@zamirzac.com",
            name="Super Priv",
            password="StrongPassword99!",
            role=self.system_admin_role,
        )
        self.manager = User.objects.create_user(
            email="mgr.priv@zamirzac.com",
            name="Settings Mgr",
            password="StrongPassword99!",
            role=self.settings_manager_role,
        )
        self.peer_user = User.objects.create_user(
            email="peer.priv@zamirzac.com",
            name="Peer User",
            password="StrongPassword99!",
            role=self.subset_role,
        )
        self.higher_user = User.objects.create_user(
            email="higher.priv@zamirzac.com",
            name="Higher User",
            password="StrongPassword99!",
            role=self.higher_role,
        )
        self.staff_only_user = User.objects.create_user(
            email="staff.priv@zamirzac.com",
            name="Staff Only",
            password="StrongPassword99!",
            role=self.subset_role,
            is_staff=True,
        )

    def test_non_superuser_cannot_grant_is_staff_or_is_superuser(self):
        self.client.force_authenticate(user=self.manager)

        assert (
            self.client.post(
                "/api/v1/users/",
                {
                    "email": "newstaff@zamirzac.com",
                    "name": "New Staff",
                    "role": self.subset_role.id,
                    "is_staff": True,
                },
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            self.client.post(
                "/api/v1/users/",
                {
                    "email": "newsuper@zamirzac.com",
                    "name": "New Super",
                    "role": self.subset_role.id,
                    "is_superuser": True,
                },
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            self.client.patch(
                f"/api/v1/users/{self.peer_user.id}/",
                {"is_staff": True},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            self.client.patch(
                f"/api/v1/users/{self.peer_user.id}/",
                {"is_superuser": True},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

    def test_non_superuser_cannot_edit_or_delete_superuser_or_higher_access_users(self):
        self.client.force_authenticate(user=self.manager)

        assert (
            self.client.patch(f"/api/v1/users/{self.superuser.id}/", {"name": "X"}, format="json").status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert self.client.delete(f"/api/v1/users/{self.superuser.id}/").status_code == status.HTTP_403_FORBIDDEN

        assert (
            self.client.patch(f"/api/v1/users/{self.higher_user.id}/", {"name": "X"}, format="json").status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert self.client.delete(f"/api/v1/users/{self.higher_user.id}/").status_code == status.HTTP_403_FORBIDDEN

        assert (
            self.client.patch(f"/api/v1/users/{self.staff_only_user.id}/", {"name": "X"}, format="json").status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert self.client.delete(f"/api/v1/users/{self.staff_only_user.id}/").status_code == status.HTTP_403_FORBIDDEN

    def test_non_superuser_cannot_change_own_role(self):
        self.client.force_authenticate(user=self.manager)

        res = self.client.patch(
            f"/api/v1/users/{self.manager.id}/",
            {"role": self.subset_role.id},
            format="json",
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN
        self.manager.refresh_from_db()
        assert self.manager.role_id == self.settings_manager_role.id

    def test_non_superuser_cannot_assign_exceeding_or_system_role(self):
        self.client.force_authenticate(user=self.manager)

        # Assigning system role Administrator on create or update -> 403
        assert (
            self.client.post(
                "/api/v1/users/",
                {"email": "sys@zamirzac.com", "name": "Sys", "role": self.system_admin_role.id},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            self.client.patch(
                f"/api/v1/users/{self.peer_user.id}/",
                {"role": self.system_admin_role.id},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

        # Assigning non-system role with permissions manager doesn't have -> 403
        assert (
            self.client.post(
                "/api/v1/users/",
                {"email": "hi@zamirzac.com", "name": "Hi", "role": self.higher_role.id},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            self.client.patch(
                f"/api/v1/users/{self.peer_user.id}/",
                {"role": self.higher_role.id},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

    def test_non_superuser_cannot_create_or_edit_role_with_exceeding_permissions_or_touch_system_role(self):
        self.client.force_authenticate(user=self.manager)

        # Create role with permissions manager lacks -> 403
        assert (
            self.client.post(
                "/api/v1/roles/",
                {"name": "Sneaky Role", "matrix": {"Accounting": {"Approve": True}}},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

        # Create system role -> 403
        assert (
            self.client.post(
                "/api/v1/roles/",
                {"name": "Fake Sys", "is_system": True, "matrix": {"Sales": {"View": True}}},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

        # Edit existing role to add permissions manager lacks -> 403
        assert (
            self.client.patch(
                f"/api/v1/roles/{self.subset_role.id}/",
                {"matrix": {"Sales": {"View": True, "Delete": True}}},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

        # Edit system role -> 403
        assert (
            self.client.patch(
                f"/api/v1/roles/{self.system_admin_role.id}/",
                {"description": "Tampered"},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

        # Delete role with permissions manager lacks -> 403
        assert self.client.delete(f"/api/v1/roles/{self.higher_role.id}/").status_code == status.HTTP_403_FORBIDDEN

        # Create & edit role within manager's own permissions -> 201 / 200
        res_ok = self.client.post(
            "/api/v1/roles/",
            {"name": "Sales Viewer 2", "matrix": {"Sales": {"View": True}}},
            format="json",
        )
        assert res_ok.status_code == status.HTTP_201_CREATED

    def test_cannot_delete_or_deactivate_last_remaining_administrator_or_superuser(self):
        self.client.force_authenticate(user=self.superuser)

        # Only self.superuser is an active admin/superuser in setup_data
        assert (
            self.client.patch(
                f"/api/v1/users/{self.superuser.id}/",
                {"is_active": False},
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        assert (
            self.client.patch(
                f"/api/v1/users/{self.superuser.id}/",
                {"status": "Inactive"},
                format="json",
            ).status_code
            == status.HTTP_400_BAD_REQUEST
        )
        assert self.client.delete(f"/api/v1/users/{self.superuser.id}/").status_code == status.HTTP_400_BAD_REQUEST

        # Once a second active superuser exists, deactivating the first is allowed
        second_super = User.objects.create_superuser(
            email="super2.priv@zamirzac.com",
            name="Super Two",
            password="StrongPassword99!",
            role=self.system_admin_role,
        )
        res_ok = self.client.patch(
            f"/api/v1/users/{self.superuser.id}/",
            {"is_active": False},
            format="json",
        )
        assert res_ok.status_code == status.HTTP_200_OK
        assert User.objects.filter(pk=second_super.id, is_active=True).exists()

    def test_administrator_role_non_superuser_can_manage_lower_users_and_assign_subset_roles(self):
        """A non-superuser holding Administrator role can manage lower-role users, while lower roles cannot create Administrator users."""
        company_admin = User.objects.create_user(
            email="comp.admin@zamirzac.com",
            name="Company Admin",
            password="StrongPassword99!",
            role=self.system_admin_role,
        )
        self.client.force_authenticate(user=company_admin)

        # Can create a user with a lower role
        res_create = self.client.post(
            "/api/v1/users/",
            {
                "email": "managed@zamirzac.com",
                "name": "Managed User",
                "role": self.subset_role.id,
            },
            format="json",
        )
        assert res_create.status_code == status.HTTP_201_CREATED
        uid = res_create.data["id"]

        # Can edit and deactivate that lower-role user
        assert (
            self.client.patch(
                f"/api/v1/users/{uid}/",
                {"name": "Managed Updated", "status": "Inactive"},
                format="json",
            ).status_code
            == status.HTTP_200_OK
        )

        # Can assign Administrator role (subset of caller's own Administrator matrix), though cannot touch its definition
        res_assign_admin = self.client.post(
            "/api/v1/users/",
            {
                "email": "second.admin@zamirzac.com",
                "name": "Second Admin",
                "role": self.system_admin_role.id,
            },
            format="json",
        )
        assert res_assign_admin.status_code == status.HTTP_201_CREATED

        # Can delete the lower-role user
        assert self.client.delete(f"/api/v1/users/{uid}/").status_code == status.HTTP_204_NO_CONTENT

        # Still cannot edit system role definition or superusers
        assert (
            self.client.patch(
                f"/api/v1/roles/{self.system_admin_role.id}/",
                {"description": "Blocked"},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert (
            self.client.patch(
                f"/api/v1/users/{self.superuser.id}/",
                {"name": "Blocked"},
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

        # Lower role (Settings Manager) still cannot create an Administrator user
        self.client.force_authenticate(user=self.manager)
        assert (
            self.client.post(
                "/api/v1/users/",
                {
                    "email": "escalated@zamirzac.com",
                    "name": "Escalated",
                    "role": self.system_admin_role.id,
                },
                format="json",
            ).status_code
            == status.HTTP_403_FORBIDDEN
        )

    def test_is_staff_non_superuser_cannot_edit_or_delete_superuser(self):
        staff_mgr = User.objects.create_user(
            email="staff.mgr@zamirzac.com",
            name="Staff Manager",
            password="StrongPassword99!",
            role=self.settings_manager_role,
            is_staff=True,
        )
        self.client.force_authenticate(user=staff_mgr)
        assert (
            self.client.patch(f"/api/v1/users/{self.superuser.id}/", {"name": "Nope"}, format="json").status_code
            == status.HTTP_403_FORBIDDEN
        )
        assert self.client.delete(f"/api/v1/users/{self.superuser.id}/").status_code == status.HTTP_403_FORBIDDEN
