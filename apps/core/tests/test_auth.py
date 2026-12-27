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

    def test_forgot_and_reset_password_flow_single_use_and_revokes_sessions(self, client):
        """
        Forgot password never leaks token/enumeration in HTTP response, dispatches signed link via email,
        resets password once (invalidating token reuse), and revokes existing refresh tokens.
        """
        import re
        from django.core import mail
        from django.core.cache import cache

        cache.clear()
        mail.outbox.clear()

        # Login first to create an active session refresh token
        login_res = client.post(
            self.login_url,
            {"email": "admin@zamirzac.com", "password": self.password},
            content_type="application/json",
        )
        assert login_res.status_code == status.HTTP_200_OK
        old_refresh = login_res.json()["refresh"]

        # 1. Unknown email -> still returns generic 200 and sends NO email (anti-enumeration)
        unknown_res = client.post(
            reverse("forgot_password"),
            {"email": "nobody@zamirzac.com"},
            content_type="application/json",
        )
        assert unknown_res.status_code == status.HTTP_200_OK
        assert len(mail.outbox) == 0

        # 2. Known active user -> returns identical generic 200, never returns uid/token in JSON, emails link
        req_res = client.post(
            reverse("forgot_password"),
            {"email": "admin@zamirzac.com"},
            content_type="application/json",
        )
        assert req_res.status_code == status.HTTP_200_OK
        assert req_res.json() == unknown_res.json()
        assert "uid" not in req_res.json() and "token" not in req_res.json()
        assert len(mail.outbox) == 1

        # 3. Cooldown prevents repeat inbox flooding within 60s
        dup_res = client.post(
            reverse("forgot_password"),
            {"email": "admin@zamirzac.com"},
            content_type="application/json",
        )
        assert dup_res.status_code == status.HTTP_200_OK
        assert len(mail.outbox) == 1

        email_body = mail.outbox[0].body
        m = re.search(r"/reset-password\?uid=([^&\s]+)&token=([^\s&]+)", email_body)
        assert m is not None
        uid, token = m.group(1), m.group(2)

        # 4. Weak password or tampered token must fail
        weak_res = client.post(
            reverse("reset_password_confirm"),
            {"uid": uid, "token": token, "new_password": "short", "confirm_password": "short"},
            content_type="application/json",
        )
        assert weak_res.status_code == status.HTTP_400_BAD_REQUEST

        bad_tok_res = client.post(
            reverse("reset_password_confirm"),
            {"uid": uid, "token": "tampered-token", "new_password": "ValidNew#2027", "confirm_password": "ValidNew#2027"},
            content_type="application/json",
        )
        assert bad_tok_res.status_code == status.HTTP_400_BAD_REQUEST

        # 5. Valid reset updates password & blacklists prior refresh token
        ok_res = client.post(
            reverse("reset_password_confirm"),
            {"uid": uid, "token": token, "new_password": "ValidNew#2027", "confirm_password": "ValidNew#2027"},
            content_type="application/json",
        )
        assert ok_res.status_code == status.HTTP_200_OK

        self.user.refresh_from_db()
        assert self.user.check_password("ValidNew#2027")

        # Old refresh token must now be blacklisted
        refresh_after = client.post(
            self.refresh_url,
            {"refresh": old_refresh},
            content_type="application/json",
        )
        assert refresh_after.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)

        # 6. Same single-use reset link cannot be reused again
        reuse_res = client.post(
            reverse("reset_password_confirm"),
            {"uid": uid, "token": token, "new_password": "AnotherNew#2027", "confirm_password": "AnotherNew#2027"},
            content_type="application/json",
        )
        assert reuse_res.status_code == status.HTTP_400_BAD_REQUEST

    def test_admin_send_reset_link_dispatches_email(self, client):
        """Admin send-reset-link endpoint sends reset email cleanly."""
        from django.core import mail
        from django.core.cache import cache
        from rest_framework_simplejwt.tokens import RefreshToken

        cache.clear()
        mail.outbox.clear()

        target = User.objects.create_user(
            email="staff_reset@zamirzac.com",
            name="Staff Target",
            password=self.password,
            role=self.role,
        )
        admin_token = str(RefreshToken.for_user(self.user).access_token)
        res = client.post(
            f"/api/v1/users/{target.id}/send-reset-link/",
            {},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {admin_token}",
        )
        assert res.status_code == status.HTTP_200_OK
        assert len(mail.outbox) == 1
        assert "/reset-password?uid=" in mail.outbox[0].body
