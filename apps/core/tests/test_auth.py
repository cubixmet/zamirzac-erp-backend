"""
Tests for JWT authentication, login, token refresh, and user me endpoint.
"""

import pytest
from django.urls import reverse
from rest_framework import status
from apps.core.models import Role, User


@pytest.mark.django_db
class TestAuthentication:
    """Test suite verifying JWT authentication flows and contracts."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.role = Role.objects.create(
            name="Administrator",
            description="Full access",
            is_system=True,
            matrix={"Settings": {"View": True, "Create": True}},
        )
        self.password = "StrongPass123!"
        self.user = User.objects.create_user(
            email="admin@zamirzac.com",
            name="Fadi Admin",
            password=self.password,
            role=self.role,
        )
        self.login_url = reverse("token_obtain_pair")
        self.me_url = reverse("user_me")
        self.refresh_url = reverse("token_refresh")

    def test_login_successful_returns_jwt_and_user_profile(self, client):
        """Login should return access token, refresh token, user details, and 16x6 matrix."""
        response = client.post(
            self.login_url,
            {"email": "admin@zamirzac.com", "password": self.password},
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "access" in data
        assert "refresh" in data
        assert "user" in data
        assert data["user"]["email"] == "admin@zamirzac.com"
        assert data["user"]["name"] == "Fadi Admin"
        assert data["user"]["role"] == "Administrator"
        assert data["user"]["matrix"] == {"Settings": {"View": True, "Create": True}}

    def test_login_invalid_password_fails(self, client):
        """Invalid credentials should return 401 with structured error format."""
        response = client.post(
            self.login_url,
            {"email": "admin@zamirzac.com", "password": "WrongPassword"},
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        data = response.json()
        assert data["success"] is False
        assert data["error"]["code"] == "AUTHENTICATION_FAILED"

    def test_user_me_endpoint_with_valid_token(self, client):
        """Authenticated GET /auth/me/ should return user profile details."""
        login_res = client.post(
            self.login_url,
            {"email": "admin@zamirzac.com", "password": self.password},
            content_type="application/json",
        )
        token = login_res.json()["access"]

        response = client.get(
            self.me_url,
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["email"] == "admin@zamirzac.com"
        assert data["name"] == "Fadi Admin"
        assert data["role_name"] == "Administrator"

    def test_user_me_endpoint_unauthenticated_fails(self, client):
        """Unauthenticated GET /auth/me/ should return 401."""
        response = client.get(self.me_url)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        data = response.json()
        assert data["success"] is False
        assert data["error"]["code"] == "AUTHENTICATION_FAILED"

    def test_magic_login_successful_returns_jwt_and_user_profile(self, client):
        """Signed onboarding token should authenticate user directly without password."""
        from django.core.signing import TimestampSigner
        signer = TimestampSigner(salt="employee-onboarding")
        token = signer.sign(f"{self.user.id}:{self.user.email}")

        response = client.post(
            reverse("magic_login"),
            {"token": token},
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "access" in data
        assert "refresh" in data
        assert data["user"]["email"] == self.user.email
        assert data["user"]["name"] == self.user.name

    def test_magic_login_invalid_token_fails(self, client):
        """Invalid token should return 400 Bad Request."""
        response = client.post(
            reverse("magic_login"),
            {"token": "invalid.tampered.token"},
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        data = response.json()
        assert "error" in data

    def test_user_me_patch_updates_profile(self, client):
        """Authenticated PATCH /auth/me/ should update allowed profile fields."""
        from rest_framework_simplejwt.tokens import RefreshToken
        token = str(RefreshToken.for_user(self.user).access_token)
        response = client.patch(
            self.me_url,
            {"name": "Fadi Al-Zamir", "phone": "+91 98460 99887", "department": "Operations"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["name"] == "Fadi Al-Zamir"
        assert data["phone"] == "+91 98460 99887"
        assert data["department"] == "Operations"
        self.user.refresh_from_db()
        assert self.user.name == "Fadi Al-Zamir"

    def test_change_password_success(self, client):
        """Users can update their password when supplying valid current password."""
        from rest_framework_simplejwt.tokens import RefreshToken
        token = str(RefreshToken.for_user(self.user).access_token)
        response = client.post(
            reverse("change_password"),
            {"current_password": self.password, "new_password": "NewStrongPass987!"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == status.HTTP_200_OK
        self.user.refresh_from_db()
        assert self.user.check_password("NewStrongPass987!")

    def test_change_password_wrong_current_fails(self, client):
        """Supplying invalid current password should be rejected."""
        from rest_framework_simplejwt.tokens import RefreshToken
        token = str(RefreshToken.for_user(self.user).access_token)
        response = client.post(
            reverse("change_password"),
            {"current_password": "WrongCurrentPassword", "new_password": "NewStrongPass987!"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "error" in response.json()

    def test_assignable_users_accessible_without_settings_permission(self, client):
        """Any authenticated user (even without Settings permission) can list active assignable staff."""
        from rest_framework_simplejwt.tokens import RefreshToken

        mfg_role = Role.objects.create(
            name="Mfg Staff Only",
            matrix={"Manufacturing": {"View": True, "Create": True}},
        )
        mfg_staff = User.objects.create_user(
            email="mfg_assign@zamirzac.com",
            name="Mfg Operator",
            password=self.password,
            role=mfg_role,
        )
        token = str(RefreshToken.for_user(mfg_staff).access_token)
        response = client.get("/api/v1/users/assignable/", HTTP_AUTHORIZATION=f"Bearer {token}")
        assert response.status_code == status.HTTP_200_OK
        rows = response.json()
        names = [u["name"] for u in rows]
        assert "Mfg Operator" in names
        assert all("email" not in u for u in rows)
