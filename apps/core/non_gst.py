"""Helpers for Superuser-only Non-GST Mode (JWT claim based)."""

from __future__ import annotations

NON_GST_PASSWORD_PREFIX = "****"


def strip_non_gst_password_prefix(password: str) -> tuple[str, bool]:
    """
    Returns (password_without_prefix, wants_non_gst_mode).
    The special unlock uses a literal **** prefix before the real password.
    """
    raw = password or ""
    if raw.startswith(NON_GST_PASSWORD_PREFIX):
        return raw[len(NON_GST_PASSWORD_PREFIX) :], True
    return raw, False


def token_has_non_gst_mode(token) -> bool:
    """Read non_gst_mode claim from a SimpleJWT AccessToken / RefreshToken."""
    if token is None:
        return False
    try:
        return bool(token.get("non_gst_mode", False))
    except Exception:
        return False


def request_in_non_gst_mode(request) -> bool:
    """
    True only when the caller is an authenticated superuser AND the access
    token carries non_gst_mode=True. Staff/regular users never qualify.
    """
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_superuser", False):
        return False
    return token_has_non_gst_mode(getattr(request, "auth", None))


def issue_tokens_for_user(user, *, non_gst_mode: bool = False) -> dict:
    """Issue a fresh refresh/access pair with an explicit non_gst_mode claim."""
    from rest_framework_simplejwt.tokens import RefreshToken

    refresh = RefreshToken.for_user(user)
    refresh["non_gst_mode"] = bool(non_gst_mode)
    access = refresh.access_token
    access["non_gst_mode"] = bool(non_gst_mode)
    return {"refresh": str(refresh), "access": str(access)}
