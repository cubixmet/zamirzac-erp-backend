"""
Common utility functions for Zamirzac Solutions ERP.
Includes geographic distance calculation (Haversine formula).
"""

from datetime import date
import math
import os
import re
from decimal import Decimal
from typing import Any

from django.utils.dateparse import parse_date

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value: Any) -> Any:
    """
    Neutralize CSV spreadsheet formula injection on text values while preserving
    numeric types (int, float, Decimal, including negative numbers) unchanged.
    """
    if value is None:
        return ""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return value
    text = str(value)
    stripped = text.lstrip()
    if stripped and stripped[0] in _CSV_FORMULA_PREFIXES:
        return f"'{text}"
    return text


def sanitize_csv_filename(filename: str, default: str = "export.csv") -> str:
    """Strip path traversal, quotes, and control characters from Content-Disposition filenames."""
    base = os.path.basename(str(filename or "").strip())
    base = re.sub(r'[\r\n"\'\\/;<>:|?*]+', "_", base).strip(" ._")
    if not base:
        return default
    return base


def safe_int_param(value: Any) -> int | None:
    """Safely parse a query parameter as a base-10 integer; returns None on invalid input."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text, 10)
    except (ValueError, TypeError):
        return None


def safe_date_param(value: Any) -> date | None:
    """Safely parse an ISO YYYY-MM-DD query parameter; returns None on invalid input."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return parse_date(text)
    except (ValueError, TypeError):
        return None


def get_safe_test_email_recipient() -> str | None:
    """
    Return TEST_EMAIL_RECIPIENT only when ENVIRONMENT is explicitly 'development'.
    Missing, empty, or production-like ENVIRONMENT settings fail closed (return None).
    """
    from django.conf import settings

    candidate = (getattr(settings, "TEST_EMAIL_RECIPIENT", None) or "").strip()
    if not candidate:
        return None
    env_name = (os.getenv("ENVIRONMENT") or "").strip().lower()
    if env_name != "development":
        return None
    return candidate


def haversine_distance_meters(
    lat1: float | Decimal | str,
    lon1: float | Decimal | str,
    lat2: float | Decimal | str,
    lon2: float | Decimal | str,
) -> float:
    """
    Calculates the great-circle distance between two GPS coordinates in meters
    using the Haversine formula.
    """
    # Convert inputs to float
    lat1_f = float(lat1)
    lon1_f = float(lon1)
    lat2_f = float(lat2)
    lon2_f = float(lon2)

    # Earth radius in meters
    earth_radius = 6371000.0

    phi1 = math.radians(lat1_f)
    phi2 = math.radians(lat2_f)
    delta_phi = math.radians(lat2_f - lat1_f)
    delta_lambda = math.radians(lon2_f - lon1_f)

    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * (math.sin(delta_lambda / 2.0) ** 2)
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))

    return earth_radius * c
