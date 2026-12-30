"""
API views and ViewSets for authentication, users, roles, branches, and company configuration.
"""

import logging
import re
import secrets
import string
import uuid
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.core.validators import validate_email
from django.db import connection, models, transaction
from django.http import FileResponse, Http404
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView

from apps.common.exports import TabularExportMixin
from apps.common.permissions import HasERPModulePermission
from apps.common.utils import get_safe_test_email_recipient
from apps.core.models import AuditLog, Branch, Company, Notification, Role, SystemSetting, User
from apps.core.non_gst import (
    issue_tokens_for_user,
    request_in_non_gst_mode,
    strip_non_gst_password_prefix,
)
from apps.core.serializers import (
    AuditLogSerializer,
    BranchSerializer,
    CompanySerializer,
    CustomTokenObtainPairSerializer,
    CustomTokenRefreshSerializer,
    NotificationSerializer,
    RoleSerializer,
    SystemSettingSerializer,
    UserCreateSerializer,
    UserProfileUpdateSerializer,
    UserSerializer,
    build_auth_user_payload,
)

logger = logging.getLogger(__name__)


class LogoutView(APIView):
    """
    Revokes and blacklists the user's refresh token on server-side logout.
    Prevents further use of the token even if intercepted.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get("refresh")
        if not refresh_token:
            return Response(
                {"error": "Refresh token is required for revocation."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            token = RefreshToken(refresh_token)
            token.blacklist()
            return Response(
                {"success": True, "message": "Successfully logged out and token revoked."},
                status=status.HTTP_200_OK,
            )
        except Exception as exc:
            return Response(
                {"error": f"Token invalid or already revoked: {str(exc)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )


class CustomTokenObtainPairView(TokenObtainPairView):
    """Issues JWT access and refresh tokens along with user role matrix."""

    serializer_class = CustomTokenObtainPairSerializer
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"


class MagicLoginView(APIView):
    """
    Exchanges a cryptographically signed onboarding/welcome token for full JWT access & refresh tokens.
    Enables single-click seamless dashboard entry from employee onboarding emails.
    """

    permission_classes = [AllowAny]

    def post(self, request):
        token = request.data.get("token")
        if not token:
            return Response(
                {"error": "Magic login token is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        signer = TimestampSigner(salt="employee-onboarding")
        try:
            # Token valid for 7 days (604800 seconds)
            payload = signer.unsign(token, max_age=604800)
            emp_id, email = payload.split(":", 1)
            user = User.objects.select_related("role", "branch").filter(
                email__iexact=email, is_active=True
            ).first()
            if not user:
                return Response(
                    {"error": "User account not found or is currently inactive."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        except SignatureExpired:
            return Response(
                {"error": "This login link has expired. Please sign in with your email and password."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except BadSignature:
            return Response(
                {"error": "Invalid or tampered login token."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as exc:
            return Response(
                {"error": f"Authentication failed: {str(exc)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Magic login never enters Non-GST Mode.
        tokens = issue_tokens_for_user(user, non_gst_mode=False)
        user_data = build_auth_user_payload(user, non_gst_mode=False)

        # Record successful magic login audit log
        try:
            AuditLog.objects.create(
                user=user,
                user_name=user.name,
                action="Magic Login",
                module="Authentication",
                record=user.email,
                description=f"User {user.name} ({user.email}) securely authenticated via onboarding magic link.",
            )
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        return Response(
            {
                "access": tokens["access"],
                "refresh": tokens["refresh"],
                "user": user_data,
            },
            status=status.HTTP_200_OK,
        )


class UserMeView(APIView):
    """Returns the profile and role matrix of the currently authenticated user, and allows updating profile details."""

    permission_classes = [IsAuthenticated]

    def _payload(self, request):
        data = UserSerializer(request.user).data
        data["is_superuser"] = bool(request.user.is_superuser)
        data["non_gst_mode"] = request_in_non_gst_mode(request)
        data["role"] = data.get("role_name") or (
            request.user.role.name if request.user.role else "No Role"
        )
        data["role_id"] = request.user.role.id if request.user.role else None
        data["branch"] = data.get("branch_name") or (
            request.user.branch.name if request.user.branch else None
        )
        data["branch_id"] = request.user.branch.id if request.user.branch else None
        return data

    def get(self, request):
        return Response(self._payload(request))

    def patch(self, request):
        user = request.user
        serializer = UserProfileUpdateSerializer(user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        if serializer.validated_data:
            serializer.save()
            try:
                AuditLog.objects.create(
                    user=user,
                    user_name=user.name,
                    action="Update Profile",
                    module="Authentication",
                    record=user.email,
                    description=f"User {user.name} ({user.email}) updated profile information.",
                )
            except Exception as exc:
                logger.warning("Failed recording profile update audit log: %s", exc)

        return Response(self._payload(request))


class EnterNonGstModeView(APIView):
    """
    Superuser-only: verify password prefixed with **** and re-issue JWTs with
    non_gst_mode=True without requiring a full logout/login cycle.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        password = request.data.get("password") or request.data.get("current_password") or ""
        real_password, wants_non_gst = strip_non_gst_password_prefix(password)

        # Generic failure for everyone who is not a superuser using the special prefix.
        if (
            not wants_non_gst
            or not request.user.is_superuser
            or not request.user.check_password(real_password)
        ):
            return Response(
                {"error": "Invalid credentials."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_refresh = request.data.get("refresh")
        if old_refresh:
            try:
                RefreshToken(old_refresh).blacklist()
            except Exception:
                pass

        tokens = issue_tokens_for_user(request.user, non_gst_mode=True)
        user_data = build_auth_user_payload(request.user, non_gst_mode=True)

        try:
            AuditLog.objects.create(
                user=request.user,
                user_name=request.user.name,
                action="Enter Non-GST Mode",
                module="Authentication",
                record=request.user.email,
                description=f"Superuser {request.user.name} entered Non-GST Mode.",
            )
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        return Response(
            {
                "access": tokens["access"],
                "refresh": tokens["refresh"],
                "user": user_data,
                "non_gst_mode": True,
                "message": "Non-GST Mode activated.",
            }
        )


class ExitNonGstModeView(APIView):
    """Re-issue JWTs without the Non-GST claim (return to Normal Mode)."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not request.user.is_superuser:
            return Response(
                {"error": "Only superusers can switch billing modes."},
                status=status.HTTP_403_FORBIDDEN,
            )

        old_refresh = request.data.get("refresh")
        if old_refresh:
            try:
                RefreshToken(old_refresh).blacklist()
            except Exception:
                pass

        tokens = issue_tokens_for_user(request.user, non_gst_mode=False)
        user_data = build_auth_user_payload(request.user, non_gst_mode=False)

        try:
            AuditLog.objects.create(
                user=request.user,
                user_name=request.user.name,
                action="Exit Non-GST Mode",
                module="Authentication",
                record=request.user.email,
                description=f"Superuser {request.user.name} returned to Normal Mode.",
            )
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        return Response(
            {
                "access": tokens["access"],
                "refresh": tokens["refresh"],
                "user": user_data,
                "non_gst_mode": False,
                "message": "Returned to Normal Mode.",
            }
        )


class ChangePasswordView(APIView):
    """Secure endpoint for users to change their account password."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        old_password = request.data.get("old_password") or request.data.get("current_password")
        new_password = request.data.get("new_password")

        if not isinstance(old_password, str) or not isinstance(new_password, str):
            return Response(
                {"error": "Passwords must be strings."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not old_password or not new_password:
            return Response(
                {"error": "Both current password and new password are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not user.check_password(old_password):
            return Response(
                {"error": "Current password is incorrect."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if new_password == old_password:
            return Response(
                {"error": "New password must be different from the current password."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            validate_password(new_password, user)
        except DjangoValidationError as exc:
            return Response(
                {"error": " ".join(exc.messages)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.set_password(new_password)
        user.save(update_fields=["password"])

        try:
            AuditLog.objects.create(
                user=user,
                user_name=user.name,
                action="Change Password",
                module="Authentication",
                record=user.email,
                description=f"User {user.name} ({user.email}) successfully updated account password.",
            )
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        return Response({"success": True, "message": "Password changed successfully."})


def _revoke_user_sessions(user) -> None:
    """Blacklist all active JWT refresh tokens for `user` so compromised sessions are terminated."""
    try:
        from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

        for token_obj in OutstandingToken.objects.filter(user=user):
            BlacklistedToken.objects.get_or_create(token=token_obj)
    except Exception as exc:
        logger.warning("Failed to revoke sessions for user %s: %s", getattr(user, "id", user), exc)


def _validate_strong_password(new_password: str, user=None) -> str | None:
    """Enforce at least 8 chars, one digit, one special symbol, plus Django's password validators."""
    if not new_password or len(new_password) < 8:
        return "Password must be at least 8 characters long."
    if not re.search(r"\d", new_password):
        return "Password must contain at least one number."
    if not re.search(r"[^A-Za-z0-9]", new_password):
        return "Password must contain at least one special symbol."
    try:
        validate_password(new_password, user=user)
    except DjangoValidationError as exc:
        return " ".join(exc.messages)
    return None


class ForgotPasswordView(APIView):
    """
    Public password-reset request endpoint.
    Follows OWASP Forgot Password best practices:
    - Never reveals whether an email exists (anti-enumeration 200 response).
    - Enforces per-email cooldown throttling to prevent email flooding.
    - Dispatches a single-use cryptographic link strictly via email (never returned in HTTP response).
    """

    permission_classes = [AllowAny]

    GENERIC_RESPONSE = {
        "success": True,
        "message": "If an account exists for that email address, a password reset link will arrive shortly.",
    }

    def post(self, request):
        from apps.hr.services.email_notifications import (
            claim_password_reset_slot,
            release_password_reset_slot,
            send_password_reset_email,
        )

        raw_email = str(request.data.get("email") or "").strip().lower()
        try:
            validate_email(raw_email)
        except DjangoValidationError:
            return Response(
                {"error": "Please enter a valid email address."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(email__iexact=raw_email, is_active=True).first()
        if not user:
            return Response(self.GENERIC_RESPONSE, status=status.HTTP_200_OK)

        if not claim_password_reset_slot(raw_email):
            return Response(self.GENERIC_RESPONSE, status=status.HTTP_200_OK)

        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        base_url = settings.FRONTEND_URL
        reset_url = f"{base_url}/reset-password?uid={uid}&token={token}"

        res = send_password_reset_email(user=user, reset_url=reset_url)
        if not res.get("success"):
            release_password_reset_slot(raw_email)

        return Response(self.GENERIC_RESPONSE, status=status.HTTP_200_OK)


class ResetPasswordConfirmView(APIView):
    """
    Public endpoint completing password reset from an emailed single-use link.
    Verifies uid + Django cryptographic token, updates password, invalidates link,
    and revokes all active JWT refresh tokens.
    """

    permission_classes = [AllowAny]

    INVALID_LINK_MSG = "This password reset link is invalid or has expired. Please request a new reset link."

    def post(self, request):
        uid = str(request.data.get("uid") or "").strip()
        token = str(request.data.get("token") or "").strip()
        new_password = request.data.get("new_password") or ""
        confirm_password = request.data.get("confirm_password")

        if not uid or not token:
            return Response({"error": self.INVALID_LINK_MSG}, status=status.HTTP_400_BAD_REQUEST)

        if confirm_password is not None and new_password != confirm_password:
            return Response(
                {"error": "New password and confirmation do not match."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user_id = force_str(urlsafe_base64_decode(uid))
            user = User.objects.filter(pk=user_id, is_active=True).first()
        except Exception:
            user = None

        if not user or not default_token_generator.check_token(user, token):
            return Response({"error": self.INVALID_LINK_MSG}, status=status.HTTP_400_BAD_REQUEST)

        pwd_err = _validate_strong_password(new_password, user=user)
        if pwd_err:
            return Response({"error": pwd_err}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            user.set_password(new_password)
            user.save(update_fields=["password"])
            _revoke_user_sessions(user)

        try:
            AuditLog.objects.create(
                user=user,
                user_name=user.name,
                action="Password Reset",
                module="Authentication",
                record=user.email,
                description=f"User {user.name} ({user.email}) completed self-service password reset.",
            )
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        return Response(
            {
                "success": True,
                "message": "Your password has been updated. Please sign in with your new password.",
            },
            status=status.HTTP_200_OK,
        )


def sync_user_to_employee(user, raw_password=None, request_user=None, send_email=True):
    """
    Ensures an Employee record exists in apps.hr.models.Employee matching the User account,
    and optionally dispatches the welcome onboarding email.
    """
    from apps.hr.models import Employee, Department
    from apps.hr.services.email_notifications import send_employee_welcome_email

    email = (user.email or "").strip().lower()
    if not email:
        return None, None

    dept_obj = None
    if user.department:
        code_cand = user.department[:3].upper()
        dept_obj, _ = Department.objects.get_or_create(
            name=user.department,
            defaults={"code": code_cand}
        )

    employee = Employee.objects.filter(email__iexact=email).first()
    if not employee:
        count = Employee.objects.count() + 1
        code = f"EMP-{count:02d}"
        while Employee.objects.filter(code=code).exists():
            count += 1
            code = f"EMP-{count:02d}"

        employee = Employee.objects.create(
            code=code,
            name=user.name,
            email=email,
            phone=user.phone or "",
            department=dept_obj,
            status="Active" if user.status == "Active" else "Resigned" if user.status == "Inactive" else "Active",
        )
    else:
        changed = False
        if employee.name != user.name and user.name:
            employee.name = user.name
            changed = True
        if employee.phone != user.phone and user.phone:
            employee.phone = user.phone
            changed = True
        if dept_obj and employee.department != dept_obj:
            employee.department = dept_obj
            changed = True
        if changed:
            employee.save()

    email_result = None
    if send_email and raw_password:
        email_result = send_employee_welcome_email(
            employee=employee,
            raw_password=raw_password,
            request_user=request_user,
        )

    return employee, email_result


def _actor_matrix(user) -> dict:
    role = getattr(user, "role", None)
    matrix = getattr(role, "matrix", None) if role else None
    return matrix if isinstance(matrix, dict) else {}


def _matrix_exceeds_actor(candidate_matrix, actor_matrix: dict) -> bool:
    """Return True if candidate_matrix grants any permission not present in actor_matrix."""
    if not isinstance(candidate_matrix, dict):
        return False
    for module, actions in candidate_matrix.items():
        if not isinstance(actions, dict):
            if actions:
                return True
            continue
        actor_actions = actor_matrix.get(module)
        if not isinstance(actor_actions, dict):
            actor_actions = {}
        for action_name, allowed in actions.items():
            if isinstance(allowed, dict):
                actor_sub = actor_actions.get(action_name)
                actor_sub_map = actor_sub if isinstance(actor_sub, dict) else {}
                for sub_key, sub_val in allowed.items():
                    if sub_val and not bool(actor_sub_map.get(sub_key, False)):
                        return True
            elif allowed and not bool(actor_actions.get(action_name, False)):
                return True
    return False


def _role_exceeds_actor(role_obj, actor) -> bool:
    if role_obj is None or getattr(actor, "is_superuser", False):
        return False
    return _matrix_exceeds_actor(getattr(role_obj, "matrix", None), _actor_matrix(actor))


def _user_exceeds_actor(target, actor) -> bool:
    if getattr(actor, "is_superuser", False):
        return False
    if getattr(target, "is_superuser", False):
        return True
    if getattr(target, "is_staff", False) and not getattr(actor, "is_staff", False):
        return True
    return _role_exceeds_actor(getattr(target, "role", None), actor)


def _is_active_admin_or_superuser(user) -> bool:
    if not user or not user.is_active or user.status != "Active":
        return False
    if user.is_superuser:
        return True
    role = getattr(user, "role", None)
    return bool(role and (role.name == "Administrator" or role.is_system))


def _ensure_not_last_active_admin(target, *, removing_admin_access: bool) -> None:
    if not removing_admin_access or not _is_active_admin_or_superuser(target):
        return
    other_exists = (
        User.objects.filter(is_active=True, status="Active")
        .filter(
            models.Q(is_superuser=True)
            | models.Q(role__name="Administrator")
            | models.Q(role__is_system=True)
        )
        .exclude(pk=target.pk)
        .exists()
    )
    if not other_exists:
        raise ValidationError(
            {"detail": "Cannot delete or deactivate the last remaining active administrator or superuser."}
        )


def _is_truthy_flag(val) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes")
    return bool(val)


class UserViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for managing user accounts.
    Synchronizes with Employee master records and dispatches onboarding welcome emails.
    Requires 'Settings' module permissions.
    """

    queryset = User.objects.select_related("role", "branch").all()
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Settings"

    def get_serializer_class(self):
        if self.action == "create":
            return UserCreateSerializer
        return UserSerializer

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        actor = request.user
        if not getattr(actor, "is_superuser", False):
            if _is_truthy_flag(request.data.get("is_superuser")):
                raise PermissionDenied("Only a superuser can grant superuser privileges.")
            if _is_truthy_flag(request.data.get("is_staff")):
                raise PermissionDenied("Only a superuser can grant is_staff privileges.")

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if not getattr(actor, "is_superuser", False):
            assigned_role = serializer.validated_data.get("role")
            if _role_exceeds_actor(assigned_role, actor):
                raise PermissionDenied(
                    "You cannot assign a system role or a role with permissions exceeding your own."
                )

        raw_password = request.data.get("password")
        if not raw_password:
            alphabet = string.ascii_letters + string.digits
            raw_password = "".join(secrets.choice(alphabet) for _ in range(10)) + "#Z1"

        user = serializer.save()
        user.set_password(raw_password)
        user.save(update_fields=["password"])

        from apps.hr.services.email_notifications import (
            claim_welcome_email_slot,
            release_welcome_email_slot,
        )

        email = (user.email or "").strip().lower()
        should_send = claim_welcome_email_slot(email)
        employee, email_result = sync_user_to_employee(
            user=user,
            raw_password=raw_password,
            request_user=request.user,
            send_email=should_send,
        )
        if should_send and (not email_result or not email_result.get("success")):
            release_welcome_email_slot(email)

        headers = self.get_success_headers(serializer.data)
        response_data = UserSerializer(user).data
        response_data["email_status"] = email_result
        return Response(response_data, status=status.HTTP_201_CREATED, headers=headers)

    def perform_update(self, serializer):
        target = serializer.instance
        actor = self.request.user
        if not getattr(actor, "is_superuser", False):
            if target.pk != actor.pk and _user_exceeds_actor(target, actor):
                raise PermissionDenied(
                    "You cannot modify a superuser or a user with higher privileges than your own."
                )
            if "is_superuser" in self.request.data and (
                _is_truthy_flag(self.request.data.get("is_superuser")) != target.is_superuser
                or _is_truthy_flag(self.request.data.get("is_superuser"))
            ):
                raise PermissionDenied("Only a superuser can modify superuser privileges.")
            if serializer.validated_data.get("is_staff") is True and not target.is_staff:
                raise PermissionDenied("Only a superuser can grant is_staff privileges.")
            if target.pk == actor.pk and "role" in serializer.validated_data:
                if serializer.validated_data["role"] != target.role:
                    raise PermissionDenied("You cannot change your own role.")
            if "role" in serializer.validated_data:
                new_role = serializer.validated_data["role"]
                if new_role != target.role and _role_exceeds_actor(new_role, actor):
                    raise PermissionDenied(
                        "You cannot assign a system role or a role with permissions exceeding your own."
                    )

        next_active = serializer.validated_data.get("is_active", target.is_active)
        next_status = serializer.validated_data.get("status", target.status)
        next_role = serializer.validated_data.get("role", target.role)
        still_admin = bool(
            next_active
            and next_status == "Active"
            and (
                target.is_superuser
                or (next_role and (next_role.name == "Administrator" or next_role.is_system))
            )
        )
        _ensure_not_last_active_admin(target, removing_admin_access=not still_admin)

        user = serializer.save()
        sync_user_to_employee(user, send_email=False)

    def destroy(self, request, *args, **kwargs):
        target = self.get_object()
        actor = request.user
        if not getattr(actor, "is_superuser", False) and _user_exceeds_actor(target, actor):
            raise PermissionDenied(
                "You cannot delete a superuser or a user with higher privileges than your own."
            )
        _ensure_not_last_active_admin(target, removing_admin_access=True)
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="resend-welcome")
    def resend_welcome(self, request, pk=None):
        from apps.hr.services.email_notifications import (
            claim_welcome_email_slot,
            release_welcome_email_slot,
        )

        user = self.get_object()
        email = (user.email or "").strip().lower()
        if not email or "@" not in email:
            return Response(
                {"success": False, "error": "User does not have a valid email configured."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not claim_welcome_email_slot(email):
            return Response(
                {
                    "success": False,
                    "error": "Welcome email was already sent recently. Please wait 60 seconds before resending.",
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        alphabet = string.ascii_letters + string.digits
        raw_password = "".join(secrets.choice(alphabet) for _ in range(10)) + "#Z1"
        user.set_password(raw_password)
        user.save(update_fields=["password"])

        employee, res = sync_user_to_employee(
            user=user,
            raw_password=raw_password,
            request_user=request.user,
            send_email=True,
        )

        if not res or not res.get("success"):
            release_welcome_email_slot(email)
            return Response(
                {"success": False, "error": res.get("error") if res else "Failed to send welcome email via SMTP."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                "success": True,
                "message": f"Welcome credentials email sent to {email}.",
                "recipient": email,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="send-reset-link")
    def send_reset_link(self, request, pk=None):
        """Admin-triggered password reset email dispatch that also revokes active sessions."""
        from apps.hr.services.email_notifications import (
            claim_password_reset_slot,
            release_password_reset_slot,
            send_password_reset_email,
        )

        target = self.get_object()
        actor = request.user
        if not getattr(actor, "is_superuser", False) and _user_exceeds_actor(target, actor):
            raise PermissionDenied("You cannot reset the password of a superuser or higher-privilege account.")

        email = (target.email or "").strip().lower()
        if not email or "@" not in email:
            return Response(
                {"success": False, "error": "User does not have a valid email configured."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not claim_password_reset_slot(email):
            return Response(
                {"success": False, "error": "Reset link was sent recently. Please wait 60 seconds."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        uid = urlsafe_base64_encode(force_bytes(target.pk))
        token = default_token_generator.make_token(target)
        base_url = settings.FRONTEND_URL
        reset_url = f"{base_url}/reset-password?uid={uid}&token={token}"

        res = send_password_reset_email(user=target, reset_url=reset_url, request_user=actor)
        if not res.get("success"):
            release_password_reset_slot(email)
            return Response(
                {"success": False, "error": res.get("error") or "Failed to send password reset email via SMTP."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        _revoke_user_sessions(target)
        return Response(
            {
                "success": True,
                "recipient": email,
                "message": f"Password reset link sent to {email} and active sessions terminated.",
            },
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["get"],
        url_path="assignable",
        permission_classes=[IsAuthenticated],
    )
    def assignable(self, request):
        """
        Lightweight active-user directory (id + display name + department)
        for assignment dropdowns across Manufacturing, Quotations, and Operations
        without exposing Settings-only email/role/permission fields.
        """
        active_users = User.objects.filter(is_active=True).order_by("name", "id")
        return Response(
            [
                {
                    "id": u.id,
                    "name": (u.name or "").strip() or (u.email.split("@")[0] if u.email else f"User {u.id}"),
                    "department": u.department or "",
                }
                for u in active_users
            ],
            status=status.HTTP_200_OK,
        )


class RoleViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for managing RBAC roles and 16x6 permission matrices.
    Requires 'Settings' module permissions.
    """

    queryset = Role.objects.all()
    serializer_class = RoleSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Settings"

    def perform_create(self, serializer):
        actor = self.request.user
        if not getattr(actor, "is_superuser", False):
            if serializer.validated_data.get("is_system"):
                raise PermissionDenied("Only a superuser can create a system role.")
            if _matrix_exceeds_actor(serializer.validated_data.get("matrix"), _actor_matrix(actor)):
                raise PermissionDenied("You cannot create a role with permissions you do not hold.")
        serializer.save()

    def perform_update(self, serializer):
        role = serializer.instance
        actor = self.request.user
        if not getattr(actor, "is_superuser", False):
            if role.is_system:
                raise PermissionDenied("Non-superusers cannot modify system roles.")
            if serializer.validated_data.get("is_system"):
                raise PermissionDenied("Only a superuser can mark a role as a system role.")
            if "matrix" in serializer.validated_data and _matrix_exceeds_actor(
                serializer.validated_data.get("matrix"), _actor_matrix(actor)
            ):
                raise PermissionDenied("You cannot grant permissions you do not hold.")
        serializer.save()

    def destroy(self, request, *args, **kwargs):
        role = self.get_object()
        if role.is_system:
            return Response(
                {"detail": "System-defined roles cannot be deleted."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not getattr(request.user, "is_superuser", False) and _matrix_exceeds_actor(
            role.matrix, _actor_matrix(request.user)
        ):
            raise PermissionDenied("You cannot delete a role with permissions you do not hold.")
        return super().destroy(request, *args, **kwargs)


class BranchViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for configurable branch master management.
    Requires 'Settings' module permissions.
    """

    queryset = Branch.objects.all()
    serializer_class = BranchSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["Settings", "Inventory", "Purchase", "Sales", "Attendance", "Manufacturing", "Quotations"]

    def get_queryset(self):
        qs = super().get_queryset()
        active_only = self.request.query_params.get("active_only")
        if active_only in ["true", "1", "True"]:
            qs = qs.filter(is_active=True)
        return qs

    def destroy(self, request, *args, **kwargs):
        from django.db.models import ProtectedError

        instance = self.get_object()
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {
                    "error": {
                        "message": (
                            f"Cannot delete branch '{instance.name}' because warehouse stock, "
                            "accounting entries, or production orders depend on it. Deactivate the location instead."
                        )
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )


class CompanyView(APIView):
    """
    Retrieves or updates the single-tenant company legal configuration.
    """

    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Settings"

    def get(self, request):
        from django.conf import settings as django_settings

        company, _ = Company.objects.get_or_create(pk=1)
        serializer = CompanySerializer(company)
        data = dict(serializer.data)
        env_name = getattr(django_settings, "COMPANY_NAME", "")
        if env_name:
            data["name"] = env_name
            data["legal_name"] = env_name
        data["logo_url"] = getattr(django_settings, "COMPANY_LOGO_URL", "") or "/icons/pwa-512x512.png"
        return Response(data)

    def put(self, request):
        company, _ = Company.objects.get_or_create(pk=1)
        serializer = CompanySerializer(company, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def patch(self, request):
        return self.put(request)


def get_default_setting_data(section: str) -> dict:
    from django.conf import settings
    from apps.core.models import Company

    company = Company.objects.first()
    env_company_name = getattr(settings, "COMPANY_NAME", "")
    company_name = env_company_name or (company.name if company else "Zamirzac Solutions")
    company_email = company.email if company else getattr(settings, "DEFAULT_FROM_EMAIL", "info@zamirzac.com")
    company_phone = company.phone if company else "+91 88916 33035"

    defaults = {
        "communication": {
            "from_name": f"{company_name} Accounts",
            "from_address": getattr(settings, "DEFAULT_FROM_EMAIL", company_email),
            "smtp_host": getattr(settings, "EMAIL_HOST", "smtp.gmail.com"),
            "smtp_port": str(getattr(settings, "EMAIL_PORT", 587)),
            "whatsapp_number": company_phone,
            "whatsapp_display_name": company_name,
            "whatsapp_provider": "WhatsApp Cloud API",
            "first_reminder": "3 days before due",
            "repeat_reminder": "Every 7 days",
            "stop_after": "4 reminders",
            "send_window": "10:00–18:00 IST",
        },
        "business": {
            "business_type": "Private Limited",
            "industry": "ID card manufacturing & printing",
            "state_reg": "32 — Kerala",
            "reg_type": "Regular",
            "return_filing": "Monthly (GSTR-1 & 3B)",
            "einvoicing": "Enabled",
            "eway_bill": "Above ₹50,000",
            "invoice_template": "Classic — blue structured",
            "billing_address": "",
            "shipping_address": "",
            "bank_details": "",
            "bank_name": "",
            "bank_account_number": "",
            "bank_ifsc": "",
            "bank_branch": "",
            "upi_id": "",
            "authorized_signatory_label": "Authorized Signatory",
            "transport_field_5_label": "Field 5",
            "default_paper_size": "A4",
            "show_previous_balance_default": True,
            "footer_note": f"Thanks for doing business with us!",
            "financial_year": "FY 2026-27 (Apr–Mar)",
            "books_begin_from": "2026-04-01",
            "currency": "INR — Indian Rupee (₹)",
            "number_format": "Indian (12,34,567.00)",
        },
        "print": {
            "printer_mode": "regular",
            "make_regular_default": True,
            "make_thermal_default": False,
            "regular_layout": "Tally Theme",
            "accent_color": "#1E40AF",
            "repeat_header_all_pages": True,
            "show_company_name": True,
            "show_company_logo": True,
            "show_company_address": True,
            "show_company_email": True,
            "show_company_phone": True,
            "show_company_gstin": True,
            "show_ship_to": True,
            "show_transport_details": True,
            "show_bank_details": True,
            "show_upi_qr": True,
            "qr_mode": "upi",
            "qr_image_url": "",
            "qr_doc_id": None,
            "show_terms": True,
            "show_signatory": True,
            "expand_table_to_page": False,
            "min_item_rows": 0,
            "show_hsn_col": True,
            "show_discount_col": True,
            "show_tax_col": True,
            "show_description": True,
            "show_total_item_qty": True,
            "show_decimals": True,
            "show_received_amount": True,
            "show_balance_amount": True,
            "show_previous_balance": True,
            "show_tax_summary": True,
            "show_amount_in_words": True,
            "amount_words_format": "Indian",
            "show_amount_grouping": True,
            "thermal_layout": "Theme 3",
            "thermal_page_size": "3 Inch",
            "thermal_custom_chars": 48,
            "thermal_bold_text": True,
            "thermal_auto_cut": False,
            "thermal_open_drawer": False,
            "thermal_extra_lines": 0,
            "thermal_show_gst": True,
            "thermal_show_footer": True,
        },
        "hr": {
            "late_deduction_enabled": True,
            "late_grace_minutes": 5,
            "late_deduction_mode": "per_minute",
            "late_fixed_rate_per_minute": "5.00",
            "auto_checkout_enabled": True,
            "default_shift_end": "17:30",
            "overtime_enabled": True,
            "overtime_grace_minutes": 60,
            "overtime_rate_mode": "multiplier",
            "overtime_rate_multiplier": "1.50",
            "overtime_fixed_hourly_rate": "100.00",
            "clockin_mobile_only": False,
            "sandwich_leave_enabled": False,
            "sandwich_apply_weekly_off": True,
            "sandwich_apply_holidays": True,
            "weekly_off_days": ["Sunday"],
            "own_vehicle_rate_per_km": "6.00",
            "company_vehicle_rate_per_km": "0.00",
            "ctc_basic_pct": "50.00",
            "ctc_hra_pct": "20.00",
            "ctc_conveyance_pct": "10.00",
            "ctc_special_pct": "20.00",
            "role_salary_splits": {},
        },
        "sales": {
            "invoice_prefix": "INV-",
            "next_invoice_number": "2641",
            "reset_numbering": "Every financial year",
            "quotation_prefix": "QT-",
            "sales_order_prefix": "SO-",
            "credit_note_prefix": "CN-",
            "prices_entered": "Exclusive of GST",
            "default_gst_id_cards": "18%",
            "default_gst_lanyards": "12%",
            "rounding": "Nearest rupee",
            "default_price_list": "Education rate card",
            "allow_price_below_min": "Needs manager approval",
            "default_payment_terms": "50% advance, balance on delivery",
            "quotation_validity_days": "15",
            "auto_payment_reminder": True,
            "payment_reminder_frequency_days": "7",
            "payment_reminder_min_balance": "100.00",
            "auto_send_payment_receipt": True,
            "payment_receipt_channel": "Email & WhatsApp",
        },
        "gst": {
            "auto_email_gstr_monthly": False,
            "gstr_recipient_email": "",
            "gstr_dispatch_day": "10",
        },
        "purchase": {
            "po_prefix": "PO-",
            "next_po_number": "0462",
            "purchase_return_prefix": "PR-",
            "payment_terms": "30 days",
            "po_terms": "1. PVC sheets must be 0.76mm ±0.02.\n2. Ribbons with less than 6 months shelf life will be rejected.\n3. Deliver to Kalamassery Main store, 9 AM–5 PM.",
            "require_gstin": True,
            "bill_approval_above_50k": True,
            "auto_match_po": True,
            "allow_ai_bill_extraction": True,
        },
        "inventory": {
            "minimum_stock_basis": "Per item (manual)",
            "valuation_method": "Weighted average",
            "dead_stock_days": "180",
            "allow_negative_stock": "No",
            "low_stock_alert": True,
            "out_of_stock_alert": True,
            "expiry_alert": True,
            "overstock_alert": False,
            "send_stock_alert_emails": True,
            "stock_alert_email_recipient": "store@zamirzac.com, admin@zamirzac.com",
            "stock_alert_frequency": "Weekly",
        },
        "manufacturing": {
            "production_order_prefix": "PRD-",
            "default_production_unit": "Kalamassery Main",
            "material_consumption": "On completion",
            "block_start_short_materials": "Yes",
            "version_boms": True,
            "require_bom_approval": False,
            "include_labour_in_cost": True,
            "default_card_wastage": "3",
            "pvc_sheet_wastage": "2.5",
            "ribbon_wastage": "4",
            "wastage_above_limit": "Needs supervisor note",
        },
        "system": {
            "timezone": "Asia/Kolkata (IST, UTC+5:30)",
            "date_format": "27 Sep 2026",
            "language": "English (India)",
            "daily_backup": True,
            "audit_trail_years": True,
            "export_non_admins": False,
        },
        "notifications": {
            "gst_due_dates": True,
            "license_device": True,
            "backup_status": False,
            "low_stock": True,
            "expiring_ribbons": True,
            "production_shortages": True,
            "payment_received": True,
            "invoice_overdue": True,
            "supplier_bill_due": True,
            "leave_requests": True,
            "birthdays": True,
            "travel_claims": False,
        },
        "license": {
            "state": "connected",
            "key": "ZS-ERP-2026-ENT-7782",
            "edition": "Enterprise Single-Node",
            "last_verified": "2026-10-20T00:00:00Z",
        },
    }
    return defaults.get(section, {})


class SystemSettingViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for managing module settings (sales, purchase, inventory,
    manufacturing, communication, notifications, system, license).
    """

    queryset = SystemSetting.objects.all()
    serializer_class = SystemSettingSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Settings"
    lookup_field = "section"

    def get_object(self):
        section = self.kwargs.get(self.lookup_field)
        obj, created = SystemSetting.objects.get_or_create(section=section)
        if created or not obj.data:
            obj.data = get_default_setting_data(section)
            obj.save(update_fields=["data"])
        self.check_object_permissions(self.request, obj)
        return obj

    def create(self, request, *args, **kwargs):
        section = request.data.get("section")
        data = request.data.get("data", {})
        if not section:
            return Response(
                {"detail": "The 'section' parameter is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(data, dict):
            return Response(
                {"detail": "The 'data' payload must be a JSON object."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        setting, _ = SystemSetting.objects.update_or_create(
            section=section,
            defaults={"data": data},
        )
        return Response(SystemSettingSerializer(setting).data, status=status.HTTP_200_OK)

    def update(self, request, *args, **kwargs):
        section = self.kwargs.get(self.lookup_field)
        data = request.data.get("data", request.data)
        if not isinstance(data, dict):
            return Response(
                {"detail": "The 'data' payload must be a JSON object."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        setting, _ = SystemSetting.objects.update_or_create(
            section=section,
            defaults={"data": data},
        )
        return Response(SystemSettingSerializer(setting).data, status=status.HTTP_200_OK)

    def partial_update(self, request, *args, **kwargs):
        return self.update(request, *args, **kwargs)

    @action(detail=False, methods=["post"], url_path="test-email")
    def test_email(self, request):
        from django.core.mail import send_mail, get_connection
        from django.conf import settings
        from apps.core.models import SystemSetting

        comm_setting = SystemSetting.objects.filter(section="communication").first()
        comm_data = comm_setting.data if comm_setting and comm_setting.data else {}

        host = comm_data.get("smtp_host") or getattr(settings, "EMAIL_HOST", "smtp.gmail.com")
        try:
            port = int(comm_data.get("smtp_port") or getattr(settings, "EMAIL_PORT", 587))
        except (ValueError, TypeError):
            port = 587
        username = comm_data.get("smtp_user") or getattr(settings, "EMAIL_HOST_USER", None)
        password = comm_data.get("smtp_password") or getattr(settings, "EMAIL_HOST_PASSWORD", None)
        from_email = comm_data.get("from_address") or getattr(settings, "DEFAULT_FROM_EMAIL", "info@zamirzac.com")

        recipient = request.data.get("recipient") or get_safe_test_email_recipient() or from_email
        try:
            validate_email(str(recipient or "").strip())
        except DjangoValidationError:
            return Response(
                {"success": False, "error": "A valid recipient email address is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            conn = get_connection(
                backend="django.core.mail.backends.smtp.EmailBackend",
                host=host,
                port=port,
                username=username,
                password=password,
                use_tls=True if port == 587 else getattr(settings, "EMAIL_USE_TLS", True),
                fail_silently=False,
            )
            send_mail(
                subject="Zamirzac Solutions ERP — SMTP Test Email",
                message=f"This is a test email confirming that your SMTP server connection ({host}:{port}) is operational.",
                from_email=from_email,
                recipient_list=[recipient],
                connection=conn,
                fail_silently=False,
            )
            return Response({"success": True, "recipient": recipient, "message": f"Test email dispatched to {recipient} via {host}:{port}"})
        except Exception as exc:
            logger.warning("SMTP test email failed for host %s:%s: %s", host, port, exc)
            return Response({"success": False, "error": "Failed to send test email via configured SMTP server."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=["post"], url_path="test-whatsapp")
    def test_whatsapp(self, request):
        import json
        import os
        import urllib.error
        import urllib.request
        from apps.core.models import AuditLog, Company

        company = Company.objects.first()
        phone = request.data.get("phone") or (company.phone if company else "+91 88916 33035")

        token = os.environ.get("WHATSAPP_API_TOKEN") or os.environ.get("WHATSAPP_TOKEN")
        phone_number_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID")

        if not token or not phone_number_id:
            # Honest response: provider credentials are not configured
            return Response(
                {
                    "success": False,
                    "status": "unconfigured",
                    "phone": phone,
                    "provider": "WhatsApp Cloud API",
                    "message": "WhatsApp Cloud API credentials (WHATSAPP_API_TOKEN, WHATSAPP_PHONE_NUMBER_ID) are not configured in environment.",
                    "delivered": False,
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        from apps.communication.services.automation import in_reply_window
        from apps.communication.services.whatsapp import normalize_phone_number

        if not in_reply_window(phone):
            return Response(
                {
                    "success": False,
                    "status": "outside_24h",
                    "phone": phone,
                    "message": "First send any WhatsApp message from this phone to the business number, then test again.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            clean_phone = normalize_phone_number(str(phone))
            url = f"https://graph.facebook.com/{settings.WHATSAPP_GRAPH_VERSION}/{phone_number_id}/messages"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            payload = {
                "messaging_product": "whatsapp",
                "to": clean_phone,
                "type": "text",
                "text": {"body": f"Zamirzac ERP test notification sent to {phone}"},
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp_body = resp.read().decode("utf-8")
                res_data = json.loads(resp_body) if resp_body else {}
                msg_id = res_data.get("messages", [{}])[0].get("id", "queued")

                try:
                    AuditLog.objects.create(
                        user=request.user,
                        user_name=getattr(request.user, "name", None) or request.user.email,
                        action="WhatsApp Message Dispatched",
                        module="Communication",
                        record=phone,
                        description=f"WhatsApp test notification dispatched via Cloud API. Message ID: {msg_id}",
                    )
                except Exception:
                    pass

                return Response(
                    {
                        "success": True,
                        "status": "dispatched",
                        "phone": phone,
                        "provider": "WhatsApp Cloud API",
                        "message_id": msg_id,
                        "message": f"Test WhatsApp message dispatched successfully to {phone}",
                        "delivered": False,
                    },
                    status=status.HTTP_200_OK,
                )
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8") if err.fp else ""
            try:
                err_json = json.loads(err_body)
                error_msg = err_json.get("error", {}).get("message", err.reason)
            except Exception:
                error_msg = err.reason or str(err)
            return Response(
                {
                    "success": False,
                    "status": "provider_error",
                    "phone": phone,
                    "provider": "WhatsApp Cloud API",
                    "error": error_msg,
                },
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except urllib.error.URLError as exc:
            return Response(
                {
                    "success": False,
                    "status": "connection_error",
                    "phone": phone,
                    "provider": "WhatsApp Cloud API",
                    "error": str(exc.reason),
                },
                status=status.HTTP_504_GATEWAY_TIMEOUT,
            )

    @action(detail=False, methods=["post"], url_path="dispatch-gstr")
    def dispatch_gstr(self, request):
        """
        Manually or programmatically triggers monthly GSTR-1 and GSTR-3B compilation
        and email dispatch with attached CSV files.
        """
        from apps.finance.gstr_service import dispatch_monthly_gstr_email
        recipients = request.data.get("recipients")
        res = dispatch_monthly_gstr_email(
            recipient_emails=recipients,
            request_user=request.user,
        )
        if res.get("success"):
            return Response(res, status=status.HTTP_200_OK)
        return Response(res, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=["post"], url_path="dispatch-stock-alerts")
    def dispatch_stock_alerts(self, request):
        """
        Manually or programmatically triggers evaluation of Low Stock & Dead Stock
        and dispatches advisory email notifications.
        """
        from apps.catalog.stock_alert_service import dispatch_inventory_stock_alerts_email
        recipients = request.data.get("recipients")
        dead_stock_days = request.data.get("dead_stock_days")
        res = dispatch_inventory_stock_alerts_email(
            recipient_emails=recipients,
            dead_stock_days=dead_stock_days,
            request_user=request.user,
        )
        if res.get("success"):
            return Response(res, status=status.HTTP_200_OK)
        return Response(res, status=status.HTTP_400_BAD_REQUEST)


class HealthCheckView(APIView):
    """
    Service liveness and database connectivity verification endpoint.
    Accessible without authentication for monitoring.
    """

    permission_classes = [AllowAny]

    def get(self, request):
        db_ok = True
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1;")
        except Exception:
            db_ok = False

        return Response(
            {
                "status": "healthy" if db_ok else "unhealthy",
                "database": "connected" if db_ok else "disconnected",
                "service": "Zamirzac ERP API",
            },
            status=status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE,
        )


class AuditLogViewSet(TabularExportMixin, viewsets.ReadOnlyModelViewSet):
    """
    Read-only ViewSet for immutable activity audit trail entries.
    Matches frontend src/data/audit.ts.
    """

    queryset = AuditLog.objects.select_related("user").all()
    serializer_class = AuditLogSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Settings"
    filterset_fields = ["module", "action"]
    search_fields = ["user_name", "action", "module", "record", "description"]
    export_title = "Activity & Audit Log"
    export_filename = "activity_audit_log"
    export_headers = ["Timestamp", "User", "Module", "Action", "Record", "Description"]
    export_landscape = True

    def get_export_rows(self, queryset):
        return [
            [
                log.timestamp.strftime("%Y-%m-%d %H:%M") if log.timestamp else "",
                log.user_name,
                log.module,
                log.action,
                log.record or "",
                log.description or "",
            ]
            for log in queryset
        ]


class NotificationViewSet(mixins.DestroyModelMixin, viewsets.ReadOnlyModelViewSet):
    """
    ViewSet for In-App Notifications.
    Supports list, mark-read, mark-all-read, clear-all, and live event alert synchronization.
    """

    serializer_class = NotificationSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        qs = Notification.objects.filter(models.Q(user=user) | models.Q(user__isnull=True))

        category = self.request.query_params.get("category") or self.request.query_params.get("cat")
        if category and category not in ["All", "Unread"]:
            qs = qs.filter(category=category)

        unread = self.request.query_params.get("unread")
        if unread in ["true", "1", "True"]:
            qs = qs.filter(is_read=False)

        return qs.order_by("-created_at")

    def list(self, request, *args, **kwargs):
        # Auto-sync live alerts on first check if there are no existing notifications
        if not Notification.objects.exists():
            try:
                self._sync_live_alerts()
            except Exception:
                pass
        return super().list(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        notification = self.get_object()
        if notification.user_id is None:
            return Response(
                {"detail": "Global broadcast notifications cannot be deleted."},
                status=status.HTTP_405_METHOD_NOT_ALLOWED,
            )
        if notification.user_id != request.user.id:
            return Response(
                {"detail": "You can only delete your own notifications."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post", "patch"], url_path="mark-read")
    def mark_read(self, request, pk=None):
        notification = self.get_object()
        if notification.user_id is None:
            return Response(
                {"detail": "Global broadcast notifications cannot be marked read per user."},
                status=status.HTTP_405_METHOD_NOT_ALLOWED,
            )
        if notification.user_id != request.user.id:
            return Response(
                {"detail": "You can only update your own notifications."},
                status=status.HTTP_403_FORBIDDEN,
            )
        read_val = request.data.get("read", True)
        if isinstance(read_val, str):
            read_val = read_val.lower() in ["true", "1"]
        notification.is_read = bool(read_val)
        notification.save(update_fields=["is_read"])
        serializer = self.get_serializer(notification)
        return Response(serializer.data)

    @action(detail=False, methods=["post"], url_path="mark-all-read")
    def mark_all_read(self, request):
        qs = self.get_queryset().filter(user=request.user, is_read=False)
        updated_count = qs.update(is_read=True)
        return Response({"success": True, "updated_count": updated_count})

    @action(detail=False, methods=["post", "delete"], url_path="clear-all")
    def clear_all(self, request):
        # Notification.is_read is a single shared row flag (no per-user read tracking),
        # so clear_all only removes personal notifications and leaves global broadcasts untouched.
        personal_qs = Notification.objects.filter(user=request.user)
        deleted_count, _ = personal_qs.delete()
        return Response({"success": True, "deleted_count": deleted_count})

    @action(detail=False, methods=["post"], url_path="sync-alerts")
    def sync_alerts(self, request):
        count = self._sync_live_alerts()
        return Response({"success": True, "new_notifications": count})

    def _sync_live_alerts(self):
        created = 0
        from django.db.models import F

        # 1. Low stock items from warehouse stock (+ items configured with auto-reorder alert)
        try:
            from apps.catalog.models import Item as CatItem, WarehouseStock

            low_stocks = WarehouseStock.objects.select_related("item", "branch").filter(
                quantity__lte=F("item__min_stock_alert")
            )[:6]
            for ws in low_stocks:
                title = f"{ws.item.name} is low on stock"
                if not Notification.objects.filter(title=title, is_read=False).exists():
                    Notification.objects.create(
                        user=None,
                        category="Low stock",
                        title=title,
                        body=f"{ws.item.code} · {float(ws.quantity)} {ws.item.uom.code if getattr(ws.item, 'uom', None) else 'Nos'} left at {ws.branch.name if ws.branch else 'Warehouse'} (min {float(ws.item.min_stock_alert or 10)})",
                        link="/purchase/orders" if getattr(ws.item, "auto_reorder_enabled", False) else "/inventory/alerts",
                    )
                    created += 1

            auto_items = CatItem.objects.filter(auto_reorder_enabled=True, status="Active", min_stock_alert__gt=0)
            for ait in auto_items:
                cur = ait.warehouse_stocks.aggregate(total=models.Sum("quantity"))["total"] or 0
                if cur <= ait.min_stock_alert:
                    title = f"Auto-reorder suggested: {ait.name}"
                    if not Notification.objects.filter(title=title, is_read=False).exists():
                        Notification.objects.create(
                            user=None,
                            category="Low stock",
                            title=title,
                            body=f"{ait.code} · Current {float(cur):g} <= Min {float(ait.min_stock_alert):g}. Open Purchase Orders to review lowest supplier & send RFQ.",
                            link="/purchase/orders",
                        )
                        created += 1
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        # 2. Sales invoices requiring payment
        try:
            from apps.sales.models import SalesInvoice

            unpaid = SalesInvoice.objects.filter(
                balance_amount__gt=0, is_non_gst=False
            ).order_by("-id")[:5]
            for inv in unpaid:
                title = f"Invoice {inv.code or inv.id} payment pending"
                if not Notification.objects.filter(title=title, is_read=False).exists():
                    Notification.objects.create(
                        user=None,
                        category="Payment",
                        title=title,
                        body=f"{inv.customer.name if inv.customer else 'Customer'} · balance due ₹{float(inv.balance_amount):,.2f}",
                        link="/sales/invoices",
                    )
                    created += 1
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        # 3. Attendance Appeals needing supervisor approval
        try:
            from apps.hr.models import AttendanceAppeal

            pending_appeals = AttendanceAppeal.objects.filter(status="Pending").select_related("employee")[:5]
            for app in pending_appeals:
                title = f"Attendance appeal from {app.employee.name}"
                if not Notification.objects.filter(title=title, is_read=False).exists():
                    Notification.objects.create(
                        user=None,
                        category="Approval",
                        title=title,
                        body=f"{app.code} · {app.punch_type} review requested on {app.date}",
                        link="/attendance/appeals",
                    )
                    created += 1
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        # 4. Quotations accepted or awaiting client confirmation
        try:
            from apps.sales.models import Quotation

            quotes = Quotation.objects.order_by("-id")[:3]
            for q in quotes:
                title = f"Quotation {q.code or q.id} for {q.customer.name if q.customer else 'Customer'}"
                if not Notification.objects.filter(title=title, is_read=False).exists():
                    Notification.objects.create(
                        user=None,
                        category="Quotation",
                        title=title,
                        body=f"Status: {q.status} · Amount: ₹{float(q.total_amount):,.2f}",
                        link="/quotations/list",
                    )
                    created += 1
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        # 5. Pending Purchase bills / orders
        try:
            from apps.purchases.models import PurchaseBill

            bills = PurchaseBill.objects.order_by("-id")[:3]
            for b in bills:
                title = f"Purchase bill {b.code or b.supplier_bill_no or b.id}"
                if not Notification.objects.filter(title=title, is_read=False).exists():
                    Notification.objects.create(
                        user=None,
                        category="Purchase",
                        title=title,
                        body=f"Supplier: {b.supplier.name if b.supplier else 'Vendor'} · ₹{float(b.total_amount):,.2f} ({b.stage})",
                        link="/purchase/bills",
                    )
                    created += 1
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        # 6. Pending leave requests
        try:
            from apps.hr.models import LeaveRequest

            pending_leaves = LeaveRequest.objects.filter(status__in=["Requested", "Pending"]).count()
            if pending_leaves > 0:
                title = f"{pending_leaves} leave request{'s' if pending_leaves > 1 else ''} pending approval"
                if not Notification.objects.filter(title=title, is_read=False).exists():
                    Notification.objects.create(
                        user=None,
                        category="Employee",
                        title=title,
                        body="Employee leave applications awaiting manager approval",
                        link="/attendance/leave",
                    )
                    created += 1
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        # 7. Due CRM Meetings & Follow-ups (exact scheduled date & time arrived or overdue)
        try:
            from apps.sales.models import SalesFollowUp

            now_local = timezone.localtime()
            today = now_local.date()
            due_meetings = SalesFollowUp.objects.filter(
                status__in=["Scheduled", "Overdue"],
                scheduled_date__lte=today,
            ).order_by("scheduled_date", "scheduled_time")[:10]
            for fu in due_meetings:
                if not fu.is_due_now(now_local):
                    continue
                time_part = f" at {fu.scheduled_time.strftime('%H:%M')}" if fu.scheduled_time else ""
                title = f"{fu.follow_up_type} due ({fu.code}): {fu.customer}"
                if not Notification.objects.filter(title=title, is_read=False).exists():
                    Notification.objects.create(
                        user=None,
                        category="Automation",
                        title=title,
                        body=f"{fu.contact or fu.customer}{f' ({fu.contact_phone})' if fu.contact_phone else ''} · {fu.scheduled_date}{time_part} ({fu.assigned})",
                        link="/crm/follow-ups",
                    )
                    created += 1
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        # 8. Overdue external stock loans awaiting return
        try:
            from apps.catalog.models import StockTransfer

            today = timezone.localdate()
            overdue_loans = StockTransfer.objects.filter(
                transfer_type__in=["Loan Out", "Loan In"],
                expected_return_date__lte=today,
                returned_quantity__lt=F("quantity"),
            ).select_related("item")[:5]
            for loan in overdue_loans:
                rem = float((loan.quantity or 0) - (loan.returned_quantity or 0))
                title = f"Stock loan return due: {loan.code}"
                if not Notification.objects.filter(title=title, is_read=False).exists():
                    Notification.objects.create(
                        user=None,
                        category="Low stock",
                        title=title,
                        body=f"{loan.item.name} · {rem:g} pending with {loan.party_name or 'External partner'} (due {loan.expected_return_date})",
                        link="/inventory/transfers",
                    )
                    created += 1
        except Exception as exc:
            logger.warning("Deferred core operation failed: %s", exc)

        return created


class DashboardSummaryView(APIView):
    """
    Aggregates live KPIs, recent transactions, low stock items, and timeseries
    series for the main ERP Dashboard screen.
    """

    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Dashboard"

    def get(self, request):
        from datetime import date, timedelta
        from decimal import Decimal
        from django.db.models import F, Sum
        from django.utils import timezone
        from apps.catalog.models import Item
        from apps.finance.models import BankAccount, CashAccount
        from apps.purchases.models import PurchaseBill
        from apps.sales.models import SalesInvoice

        period = (request.query_params.get("period") or "month").strip().lower()
        month_param = (request.query_params.get("month") or "").strip()
        from_param = (request.query_params.get("from_date") or "").strip()
        to_param = (request.query_params.get("to_date") or "").strip()
        today = timezone.localdate()

        user = request.user
        role_name = getattr(getattr(user, "role", None), "name", "")
        is_general_staff = (
            role_name == "General Staff"
            or ("staff" in role_name.lower() and "admin" not in role_name.lower())
        ) and not (user.is_superuser or user.is_staff)

        if is_general_staff:
            return Response(
                {
                    "totals": {
                        "sales": 0.0,
                        "purchase": 0.0,
                        "purchases": 0.0,
                        "receivables": 0.0,
                        "payables": 0.0,
                        "cash_balance": 0.0,
                        "bank_balance": 0.0,
                        "profit": 0.0,
                        "net_profit": 0.0,
                    },
                    "series": [],
                    "recent_sales": [],
                    "recent_purchases": [],
                    "low_stock": [],
                    "outstanding_invoices": [],
                    "recent_payments": [],
                    "activities": [],
                }
            )

        import calendar as pycal
        from django.utils.dateparse import parse_date

        end_date = today
        if month_param and len(month_param) == 7 and "-" in month_param:
            try:
                y_str, m_str = month_param.split("-", 1)
                yr, mo = int(y_str), int(m_str)
                _, last_d = pycal.monthrange(yr, mo)
                start_date = date(yr, mo, 1)
                end_date = date(yr, mo, last_d)
                period = "month_pick"
            except Exception:
                start_date = today.replace(day=1)
        elif period == "today":
            start_date = today
            end_date = today
        elif period == "week":
            start_date = today - timedelta(days=6)
            end_date = today
        elif period == "last_month":
            first_this = today.replace(day=1)
            last_prev = first_this - timedelta(days=1)
            start_date = last_prev.replace(day=1)
            end_date = last_prev
        elif period == "month":
            start_date = today.replace(day=1)
            end_date = today
        elif period == "year":
            start_date = (
                today.replace(month=4, day=1)
                if today.month >= 4
                else date(today.year - 1, 4, 1)
            )
            end_date = today
        elif period == "custom":
            parsed_from = parse_date(from_param) if from_param else None
            parsed_to = parse_date(to_param) if to_param else None
            start_date = parsed_from or (today - timedelta(days=30))
            end_date = parsed_to or today
            if end_date < start_date:
                start_date, end_date = end_date, start_date
        else:
            start_date = today - timedelta(days=30)
            end_date = today

        # 1. Total Sales in period
        # Normal Mode never includes Non-GST bills in statutory / default KPIs.
        # Non-GST Mode shows only Non-GST bill totals for the authorized superuser.
        sales_qs = SalesInvoice.objects.exclude(status__in=["Draft", "Cancelled"])
        if request_in_non_gst_mode(request):
            sales_qs = sales_qs.filter(is_non_gst=True)
        else:
            sales_qs = sales_qs.filter(is_non_gst=False)
        period_sales_qs = sales_qs.filter(invoice_date__gte=start_date, invoice_date__lte=end_date)
        period_sales = (
            period_sales_qs.aggregate(total=Sum("total_amount"))["total"]
            or Decimal("0.00")
        )

        # 2. Total Purchases in period
        purchases_qs = PurchaseBill.objects.exclude(stage__in=["Draft", "Cancelled"])
        period_purchases_qs = purchases_qs.filter(bill_date__gte=start_date, bill_date__lte=end_date)
        period_purchases = (
            period_purchases_qs.aggregate(total=Sum("total_amount"))["total"]
            or Decimal("0.00")
        )

        # 3. Total Receivables (aggregate open balances > 0 to utilize index and avoid scanning paid history)
        receivables = (
            sales_qs.filter(balance_amount__gt=0).aggregate(balance=Sum("balance_amount"))["balance"]
            or Decimal("0.00")
        )

        # 4. Total Payables (aggregate open balances > 0 to utilize index and avoid scanning paid history)
        payables = (
            purchases_qs.filter(balance_amount__gt=0).aggregate(balance=Sum("balance_amount"))["balance"]
            or Decimal("0.00")
        )

        # 5. Cash & Bank Balances (live GL: opening + Posted debits - Posted credits)
        from apps.finance.models import Account, JournalEntryLine

        def _live_gl_group_balance(gl_ids: list[int], fallback_code: str) -> Decimal:
            unique_ids = sorted(set(i for i in gl_ids if i))
            if not unique_ids:
                unique_ids = list(
                    Account.objects.filter(code=fallback_code, is_active=True).values_list("id", flat=True)
                )
            if not unique_ids:
                return Decimal("0.00")
            opening = (
                Account.objects.filter(id__in=unique_ids).aggregate(total=Sum("opening_balance"))["total"]
                or Decimal("0.00")
            )
            agg = JournalEntryLine.objects.filter(
                account_id__in=unique_ids,
                journal_entry__status="Posted",
            ).aggregate(dr=Sum("debit_amount"), cr=Sum("credit_amount"))
            dr = agg["dr"] or Decimal("0.00")
            cr = agg["cr"] or Decimal("0.00")
            return opening + dr - cr

        cash_gl_ids = list(
            CashAccount.objects.filter(is_active=True).values_list("gl_account_id", flat=True)
        )
        bank_gl_ids = list(
            BankAccount.objects.filter(is_active=True).values_list("gl_account_id", flat=True)
        )
        cash_balance = _live_gl_group_balance(cash_gl_ids, "1110")
        bank_balance = _live_gl_group_balance(bank_gl_ids, "1120")

        # 6. Net Profit
        net_profit = period_sales - period_purchases

        # 7. Recent 5 Sales (within selected range)
        recent_sales = [
            {
                "id": inv.code or f"INV-{inv.id}",
                "party": inv.customer.name if inv.customer else "Customer",
                "date": str(inv.invoice_date),
                "total": float(inv.total_amount),
                "status": inv.status,
            }
            for inv in period_sales_qs.select_related("customer").order_by(
                "-invoice_date", "-id"
            )[:5]
        ]

        # 8. Recent 5 Purchases (within selected range)
        recent_purchases = [
            {
                "id": bill.code or bill.supplier_bill_no or f"BILL-{bill.id}",
                "party": bill.supplier.name if bill.supplier else "Supplier",
                "date": str(bill.bill_date),
                "total": float(bill.total_amount),
                "status": bill.payment_status,
            }
            for bill in period_purchases_qs.select_related("supplier").order_by(
                "-bill_date", "-id"
            )[:5]
        ]

        # 9. Low stock alerts
        from apps.catalog.models import WarehouseStock

        low_stocks = (
            WarehouseStock.objects.select_related("item", "branch")
            .filter(quantity__lte=F("item__min_stock_alert"))
            .order_by("quantity")[:6]
        )
        low_stock_items = [
            {
                "item": ws.item.name,
                "sku": ws.item.code,
                "qty": float(ws.quantity),
                "reorder": float(ws.item.min_stock_alert or 50),
                "warehouse": ws.branch.name if ws.branch else "Kalamassery",
            }
            for ws in low_stocks
        ]
        if not low_stock_items:
            zero_stock_items = Item.objects.filter(
                status="Active",
                min_stock_alert__gt=0,
                warehouse_stocks__isnull=True,
            )[:6]
            low_stock_items = [
                {
                    "item": it.name,
                    "sku": it.code,
                    "qty": 0.0,
                    "reorder": float(it.min_stock_alert or 0),
                    "warehouse": "No stock",
                }
                for it in zero_stock_items
            ]

        # 10. Generate live chart series aggregated from actual Sales & Purchases in [start_date, end_date]
        sales_rows_raw = list(period_sales_qs.values("invoice_date", "total_amount", "balance_amount"))
        purch_rows_raw = list(period_purchases_qs.values("bill_date", "total_amount", "balance_amount"))

        series = []
        if period == "year":
            months_seq = []
            cur_m = start_date.replace(day=1)
            while cur_m <= end_date:
                months_seq.append((cur_m.year, cur_m.month, cur_m.strftime("%b")))
                next_m = cur_m.month + 1
                cur_m = date(cur_m.year + (1 if next_m > 12 else 0), 1 if next_m > 12 else next_m, 1)
            for yr, mo, lbl in months_seq:
                s_val = sum(float(r["total_amount"] or 0) for r in sales_rows_raw if r["invoice_date"].year == yr and r["invoice_date"].month == mo)
                p_val = sum(float(r["total_amount"] or 0) for r in purch_rows_raw if r["bill_date"].year == yr and r["bill_date"].month == mo)
                rec_v = sum(float(r["balance_amount"] or 0) for r in sales_rows_raw if r["invoice_date"].year == yr and r["invoice_date"].month == mo)
                pay_v = sum(float(r["balance_amount"] or 0) for r in purch_rows_raw if r["bill_date"].year == yr and r["bill_date"].month == mo)
                series.append({"label": lbl, "sales": round(s_val), "purchase": round(p_val), "revenue": round(s_val), "expenses": round(p_val), "profit": round(s_val - p_val), "receivable": round(rec_v), "payable": round(pay_v)})
        elif (end_date - start_date).days <= 14:
            cur_d = start_date
            while cur_d <= end_date:
                s_val = sum(float(r["total_amount"] or 0) for r in sales_rows_raw if r["invoice_date"] == cur_d)
                p_val = sum(float(r["total_amount"] or 0) for r in purch_rows_raw if r["bill_date"] == cur_d)
                rec_v = sum(float(r["balance_amount"] or 0) for r in sales_rows_raw if r["invoice_date"] == cur_d)
                pay_v = sum(float(r["balance_amount"] or 0) for r in purch_rows_raw if r["bill_date"] == cur_d)
                series.append({"label": cur_d.strftime("%d %b"), "sales": round(s_val), "purchase": round(p_val), "revenue": round(s_val), "expenses": round(p_val), "profit": round(s_val - p_val), "receivable": round(rec_v), "payable": round(pay_v)})
                cur_d += timedelta(days=1)
        else:
            # Split range into ~4-5 weekly buckets
            cur_d = start_date
            wk_idx = 1
            while cur_d <= end_date:
                wk_end = min(end_date, cur_d + timedelta(days=6))
                lbl = f"{cur_d.day}-{wk_end.day} {wk_end.strftime('%b')}"
                s_val = sum(float(r["total_amount"] or 0) for r in sales_rows_raw if cur_d <= r["invoice_date"] <= wk_end)
                p_val = sum(float(r["total_amount"] or 0) for r in purch_rows_raw if cur_d <= r["bill_date"] <= wk_end)
                rec_v = sum(float(r["balance_amount"] or 0) for r in sales_rows_raw if cur_d <= r["invoice_date"] <= wk_end)
                pay_v = sum(float(r["balance_amount"] or 0) for r in purch_rows_raw if cur_d <= r["bill_date"] <= wk_end)
                series.append({"label": lbl, "sales": round(s_val), "purchase": round(p_val), "revenue": round(s_val), "expenses": round(p_val), "profit": round(s_val - p_val), "receivable": round(rec_v), "payable": round(pay_v)})
                cur_d = wk_end + timedelta(days=1)
                wk_idx += 1

        # 10. Outstanding Invoices (Receivables ageing)
        outstanding_qs = sales_qs.filter(balance_amount__gt=0).select_related("customer").order_by("-invoice_date")[:5]
        outstanding_invoices = [
            {
                "id": inv.code or f"INV-{inv.id}",
                "party": inv.customer.name if inv.customer else "Customer",
                "place": inv.customer.city or "Kerala",
                "due": float(inv.balance_amount),
                "days": (today - inv.invoice_date).days if inv.invoice_date else 0,
            }
            for inv in outstanding_qs
        ]

        # 11. Recent Payments
        from apps.sales.models import CustomerPayment
        payments_qs = CustomerPayment.objects.select_related("customer", "invoice").order_by("-payment_date", "-id")[:5]
        recent_payments = [
            {
                "id": p.code or f"RCPT-{p.id}",
                "party": p.customer.name if p.customer else (p.invoice.customer.name if p.invoice and p.invoice.customer else "Customer"),
                "mode": f"In · {p.payment_mode}",
                "amount": float(p.amount),
                "status": p.status,
            }
            for p in payments_qs
        ]

        # 12. Scheduled & Due CRM Follow-ups (today or overdue)
        from apps.sales.models import SalesFollowUp

        now_local = timezone.localtime()
        local_today = now_local.date()
        due_fu_qs = SalesFollowUp.objects.filter(
            status__in=["Scheduled", "Overdue"],
            scheduled_date__lte=local_today,
        ).order_by("scheduled_date", "scheduled_time", "-id")[:8]
        due_followups = [
            {
                "id": fu.code or f"FU-{fu.id}",
                "backend_id": fu.id,
                "customer": fu.customer,
                "contact": fu.contact or "",
                "contact_phone": fu.contact_phone or "",
                "type": fu.follow_up_type,
                "date": str(fu.scheduled_date),
                "time": fu.scheduled_time.strftime("%H:%M") if fu.scheduled_time else "",
                "assigned": fu.assigned or "Sales Team",
                "notes": fu.notes or "",
                "status": "Overdue" if fu.is_due_now(now_local) else fu.status,
                "is_overdue": fu.is_due_now(now_local),
            }
            for fu in due_fu_qs
        ]

        # 13. Recent Activities from AuditLog
        from apps.core.models import AuditLog
        activities_list = [
            {
                "who": log.user_name or "System",
                "what": f"{log.action} {log.module}: {log.record or log.description}",
                "when": log.timestamp.strftime("%d %b %H:%M") if log.timestamp else "Recently",
            }
            for log in AuditLog.objects.order_by("-timestamp")[:6]
        ]

        return Response(
            {
                "totals": {
                    "sales": float(period_sales),
                    "purchase": float(period_purchases),
                    "purchases": float(period_purchases),
                    "receivables": float(receivables),
                    "payables": float(payables),
                    "cash_balance": float(cash_balance),
                    "bank_balance": float(bank_balance),
                    "profit": float(net_profit),
                    "net_profit": float(net_profit),
                },
                "series": series,
                "recent_sales": recent_sales,
                "recent_purchases": recent_purchases,
                "low_stock": low_stock_items,
                "due_followups": due_followups,
                "outstanding_invoices": outstanding_invoices,
                "recent_payments": recent_payments,
                "activities": activities_list,
            }
        )


class CompanyDocumentViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for CompanyDocument repository.
    Supports category filtering, keyword search, file upload and deletion.
    """

    from apps.core.models import CompanyDocument
    from apps.core.serializers import CompanyDocumentSerializer

    queryset = CompanyDocument.objects.select_related("uploaded_by").all()
    serializer_class = CompanyDocumentSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Documents"
    action_permissions_map = {"download": "View"}

    @action(detail=True, methods=["get"], url_path="download")
    def download(self, request, pk=None):
        import os
        import re

        doc = self.get_object()
        if not doc.file:
            raise Http404("Document file not found.")
        raw_name = (doc.file.name or doc.name or f"document-{doc.pk}").replace("\\", "/")
        base_name = os.path.basename(raw_name)
        safe_name = re.sub(r'[\x00-\x1f\x7f"\\/;<>:|?*]+', "_", base_name).replace("..", "_").strip(" ._")
        filename = safe_name or f"document-{doc.pk}"
        response = FileResponse(doc.file.open("rb"), as_attachment=True, filename=filename)
        response["X-Content-Type-Options"] = "nosniff"
        return response

    def get_queryset(self):
        from apps.core.models import CompanyDocument
        qs = CompanyDocument.objects.select_related("uploaded_by").all()
        cat = self.request.query_params.get("category")
        q = self.request.query_params.get("q")
        if cat and cat != "all":
            qs = qs.filter(category=cat)
        if q:
            from django.db.models import Q
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(code__icontains=q)
                | Q(related_record__icontains=q)
                | Q(related_description__icontains=q)
            )
        record = self.request.query_params.get("record") or self.request.query_params.get("related_record")
        if record:
            qs = qs.filter(related_record__iexact=record)
        return qs

    def perform_create(self, serializer):
        from django.utils import timezone

        file_obj = self.request.FILES.get("file")
        max_doc_bytes = 20 * 1024 * 1024
        if file_obj and file_obj.size and file_obj.size > max_doc_bytes:
            raise ValidationError({"file": "Uploaded document exceeds maximum size of 20 MB."})
        code = f"DOC-{timezone.now().strftime('%Y%m')}-{uuid.uuid4().hex[:8].upper()}"
        size_bytes = file_obj.size if file_obj else 0
        name = serializer.validated_data.get("name")
        if not name and file_obj:
            name = file_obj.name
        serializer.save(
            code=code,
            name=name or "Document",
            size_bytes=size_bytes,
            uploaded_by=self.request.user if self.request.user.is_authenticated else None,
        )


class TabularExportView(APIView):
    """
    Server-side CSV, Excel (.xlsx), and PDF generator for client-assembled financial
    statements and report tables. Enforces Export RBAC on the target module.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        from apps.common.exports import export_tabular_response

        data = request.data if isinstance(request.data, dict) else {}
        module = str(data.get("module") or "Reports").strip()
        user = request.user
        if not getattr(user, "is_superuser", False):
            role = getattr(user, "role", None)
            matrix = getattr(role, "matrix", {}) if role else {}
            mod_perms = matrix.get(module, {}) if isinstance(matrix, dict) else {}
            if not isinstance(mod_perms, dict) or not mod_perms.get("Export", False):
                return Response(
                    {"error": {"code": "PERMISSION_DENIED", "message": f"Export permission required for {module}."}},
                    status=status.HTTP_403_FORBIDDEN,
                )

        fmt = str(data.get("format") or "csv").strip().lower()
        title = str(data.get("title") or "ERP Report").strip()[:160]
        subtitle = str(data.get("subtitle") or "").strip()[:240]
        filename = str(data.get("filename") or title.lower().replace(" ", "_")).strip()[:100]
        headers = data.get("headers") or []
        rows = data.get("rows") or []
        totals = data.get("totals")
        landscape_mode = data.get("landscape")
        paper_size = str(data.get("paper") or "A4").strip().upper()

        if not isinstance(headers, list) or not headers or len(headers) > 40:
            return Response(
                {"error": {"message": "headers must be a non-empty list of up to 40 columns."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(rows, list) or len(rows) > 10000:
            return Response(
                {"error": {"message": "rows must be a list of at most 10,000 rows."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        clean_headers = [str(h) for h in headers]
        clean_rows = [list(r) if isinstance(r, (list, tuple)) else [r] for r in rows]
        clean_totals = list(totals) if isinstance(totals, (list, tuple)) else None

        try:
            return export_tabular_response(
                fmt,
                title=title,
                subtitle=subtitle,
                sheet_name=title[:31] or "Report",
                headers=clean_headers,
                rows=clean_rows,
                filename_stem=filename,
                totals=clean_totals,
                landscape_mode=landscape_mode if isinstance(landscape_mode, bool) else None,
                paper_size=paper_size,
            )
        except ValueError as exc:
            return Response({"error": {"message": str(exc)}}, status=status.HTTP_400_BAD_REQUEST)


def handle_order_handover_request(request, *, sales_order=None, production_order=None):
    """
    Shared handler for GET/POST rich-text handover documentation on both
    Sales Orders and Production Orders.
    """
    from apps.common.utils import sanitize_rich_html
    from apps.core.models import OrderHandoverNote
    from apps.core.serializers import OrderHandoverNoteSerializer

    target = sales_order or production_order
    entries_qs = (
        OrderHandoverNote.objects.filter(sales_order=sales_order)
        if sales_order is not None
        else OrderHandoverNote.objects.filter(production_order=production_order)
    )
    if request.method == "GET":
        return Response(
            {
                "handover_doc": target.handover_doc or "",
                "entries": OrderHandoverNoteSerializer(entries_qs, many=True).data,
            },
            status=status.HTTP_200_OK,
        )

    # POST: optionally update pinned handover_doc and/or append chronological note entry
    if "handover_doc" in request.data:
        target.handover_doc = sanitize_rich_html(request.data.get("handover_doc"))
        target.save(update_fields=["handover_doc", "updated_at"])

    note_raw = request.data.get("note_html")
    stage = str(request.data.get("stage") or "Design").strip()
    valid_stages = {c[0] for c in OrderHandoverNote.STAGE_CHOICES}
    if stage not in valid_stages:
        stage = "Design"

    created_entry = None
    cleaned_note = sanitize_rich_html(note_raw) if note_raw else ""
    if cleaned_note:
        author_name = (
            getattr(request.user, "name", "")
            or getattr(request.user, "email", "")
            or "Staff"
        )
        created_entry = OrderHandoverNote.objects.create(
            sales_order=sales_order,
            production_order=production_order,
            stage=stage,
            note_html=cleaned_note,
            author=request.user if request.user.is_authenticated else None,
            author_name=author_name,
        )

    if not created_entry and "handover_doc" not in request.data:
        return Response(
            {"error": "Provide handover_doc or a non-empty note_html."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return Response(
        {
            "success": True,
            "handover_doc": target.handover_doc or "",
            "entry": OrderHandoverNoteSerializer(created_entry).data if created_entry else None,
            "entries": OrderHandoverNoteSerializer(entries_qs, many=True).data,
        },
        status=status.HTTP_201_CREATED if created_entry else status.HTTP_200_OK,
    )


def _user_has_perm(user, module: str, action: str) -> bool:
    if not user or not user.is_authenticated:
        return False
    if getattr(user, "is_superuser", False):
        return True
    role = getattr(user, "role", None)
    if not role or not isinstance(getattr(role, "matrix", None), dict):
        return False
    return bool(role.matrix.get(module, {}).get(action))


class OrderTrackerView(APIView):
    """
    Centralized live order status feed combining Sales Orders, linked Production Orders,
    and handover summaries for the topbar/dashboard Order Status Tracker.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from apps.manufacturing.models import ProductionOrder
        from apps.sales.models import SalesOrder

        can_view_sales = _user_has_perm(request.user, "Sales", "View")
        can_view_mfg = _user_has_perm(request.user, "Manufacturing", "View")
        if not can_view_sales and not can_view_mfg:
            return Response({"results": [], "counts": {}}, status=status.HTTP_200_OK)

        can_edit_sales = _user_has_perm(request.user, "Sales", "Edit")
        can_edit_mfg = _user_has_perm(request.user, "Manufacturing", "Edit")
        include_done = str(request.query_params.get("include_done") or "").lower() in ("1", "true")

        results = []

        if can_view_sales:
            so_qs = SalesOrder.objects.select_related("customer").prefetch_related(
                "production_orders", "handover_entries"
            )
            if not include_done:
                so_qs = so_qs.exclude(status="Cancelled")
            for so in so_qs.order_by("-order_date", "-id")[:100]:
                linked_pos = list(so.production_orders.all())
                latest = so.handover_entries.first()
                results.append(
                    {
                        "uid": f"SO-{so.id}",
                        "kind": "sales_order",
                        "id": so.id,
                        "code": so.code,
                        "customer_name": so.customer.name if so.customer else "Customer",
                        "date": str(so.order_date),
                        "due_date": str(so.delivery_date or ""),
                        "total_amount": float(so.total_amount or 0),
                        "status": so.status,
                        "has_handover_doc": bool((so.handover_doc or "").strip()),
                        "latest_handover": (
                            {
                                "stage": latest.stage,
                                "author_name": latest.author_name,
                                "created_at": latest.created_at.isoformat() if latest.created_at else None,
                            }
                            if latest
                            else None
                        ),
                        "linked_production": [
                            {"id": po.id, "code": po.code, "status": po.status, "product_name": po.product.name}
                            for po in linked_pos[:5]
                        ],
                        "can_edit": can_edit_sales,
                        "route": "/sales/orders",
                        "allowed_statuses": ["Confirmed", "In production", "Ready to dispatch", "Delivered", "Invoiced", "Cancelled"],
                    }
                )

        if can_view_mfg:
            po_qs = ProductionOrder.objects.select_related("product", "customer", "sales_order").prefetch_related(
                "handover_entries"
            )
            if can_view_sales:
                po_qs = po_qs.filter(sales_order__isnull=True)
            if not include_done:
                po_qs = po_qs.exclude(status="Cancelled")
            for po in po_qs.order_by("-order_date", "-id")[:60]:
                latest = po.handover_entries.first()
                allowed = {
                    "Draft": ["Draft", "Planned", "Cancelled"],
                    "Planned": ["Draft", "Planned", "In Production", "Cancelled"],
                    "In Production": ["In Production", "Completed", "Cancelled"],
                    "Completed": ["Completed"],
                    "Cancelled": ["Cancelled"],
                }.get(po.status, [po.status])
                results.append(
                    {
                        "uid": f"MO-{po.id}",
                        "kind": "production_order",
                        "id": po.id,
                        "code": po.code,
                        "customer_name": (po.customer.name if po.customer else po.purpose_notes or po.product.name),
                        "date": str(po.order_date),
                        "due_date": "",
                        "total_amount": float(po.planned_quantity or 0),
                        "status": po.status,
                        "has_handover_doc": bool((po.handover_doc or "").strip()),
                        "latest_handover": (
                            {
                                "stage": latest.stage,
                                "author_name": latest.author_name,
                                "created_at": latest.created_at.isoformat() if latest.created_at else None,
                            }
                            if latest
                            else None
                        ),
                        "linked_production": [
                            {"id": po.id, "code": po.code, "status": po.status, "product_name": po.product.name}
                        ],
                        "can_edit": can_edit_mfg,
                        "route": "/manufacturing/orders",
                        "allowed_statuses": allowed,
                    }
                )

        return Response({"results": results}, status=status.HTTP_200_OK)


class OrderTrackerStatusUpdateView(APIView):
    """
    Updates a Sales Order or Production Order status directly from the Order Tracker
    while enforcing strict Sales/Manufacturing Edit RBAC permissions.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        from apps.manufacturing.models import ProductionOrder
        from apps.manufacturing.serializers import ProductionOrderSerializer
        from apps.sales.models import SalesOrder
        from apps.communication.tasks import notify_order_status
        from apps.sales.services.order_fulfillment import convert_sales_order_to_invoice

        kind = str(request.data.get("kind") or "").strip()
        obj_id = request.data.get("id")
        next_status = str(request.data.get("status") or "").strip()

        if kind == "sales_order":
            if not _user_has_perm(request.user, "Sales", "Edit"):
                raise PermissionDenied("You do not have Edit permission for Sales.")
            so = SalesOrder.objects.filter(pk=obj_id).first()
            if not so:
                return Response({"error": "Sales order not found."}, status=status.HTTP_404_NOT_FOUND)
            valid = {c[0] for c in SalesOrder.STATUS_CHOICES}
            if next_status not in valid:
                return Response({"error": f"Invalid status '{next_status}'."}, status=status.HTTP_400_BAD_REQUEST)
            prev_status = so.status
            so.status = next_status
            so.save(update_fields=["status", "updated_at"])
            if prev_status != next_status:
                notify_order_status(so.id, next_status)
            if prev_status != "Delivered" and next_status == "Delivered":
                try:
                    convert_sales_order_to_invoice(so, request_user=request.user)
                except Exception as exc:
                    logger.warning("Order tracker delivery auto-invoice trigger failed: %s", exc)
            return Response({"success": True, "kind": kind, "id": so.id, "status": so.status}, status=status.HTTP_200_OK)

        if kind == "production_order":
            if not _user_has_perm(request.user, "Manufacturing", "Edit"):
                raise PermissionDenied("You do not have Edit permission for Manufacturing.")
            po = ProductionOrder.objects.filter(pk=obj_id).first()
            if not po:
                return Response({"error": "Production order not found."}, status=status.HTTP_404_NOT_FOUND)
            if next_status == "Completed":
                return Response(
                    {"error": "Complete production batches from Production Orders to record actual output & reserve boxes."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            ser = ProductionOrderSerializer(po, data={"status": next_status}, partial=True, context={"request": request})
            ser.is_valid(raise_exception=True)
            ser.save()
            return Response({"success": True, "kind": kind, "id": po.id, "status": next_status}, status=status.HTTP_200_OK)

        return Response({"error": "Unsupported order kind."}, status=status.HTTP_400_BAD_REQUEST)




