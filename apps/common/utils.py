"""
Common utility functions for Zamirzac Solutions ERP.
Includes geographic distance calculation (Haversine formula).
"""

from datetime import date
import html
from html.parser import HTMLParser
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


_SAFE_RICH_TAGS = {
    "p", "br", "strong", "b", "em", "i", "u", "s", "strike",
    "ul", "ol", "li", "h1", "h2", "h3", "h4", "blockquote",
    "code", "pre", "span", "div", "mark", "hr", "a",
}
_VOID_RICH_TAGS = {"br", "hr"}
_DROP_CONTENT_TAGS = {"script", "style", "iframe", "object", "embed", "svg"}


class _SafeRichHtmlParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.out: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _DROP_CONTENT_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0 or t not in _SAFE_RICH_TAGS:
            return
        if t == "a":
            href = ""
            for k, v in attrs:
                if k.lower() == "href" and v:
                    candidate = v.strip()
                    if re.match(r"^(https?://|mailto:)", candidate, flags=re.IGNORECASE):
                        href = candidate
                    break
            if href:
                safe_href = html.escape(href, quote=True)
                self.out.append(f'<a href="{safe_href}" target="_blank" rel="noopener noreferrer">')
            else:
                self.out.append("<span>")
            return
        if t in _VOID_RICH_TAGS:
            self.out.append(f"<{t} />")
        else:
            self.out.append(f"<{t}>")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _DROP_CONTENT_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0 or t not in _SAFE_RICH_TAGS or t in _VOID_RICH_TAGS:
            return
        self.out.append(f"</{t}>")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self.out.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if self._skip_depth == 0:
            self.out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._skip_depth == 0:
            self.out.append(f"&#{name};")


def sanitize_rich_html(raw: Any) -> str:
    """
    Whitelist-sanitize rich-text HTML notes for safe storage and rendering.
    Allows basic formatting tags and http(s)/mailto links; strips scripts/handlers.
    """
    if not raw:
        return ""
    parser = _SafeRichHtmlParser()
    parser.feed(str(raw))
    parser.close()
    return "".join(parser.out).strip()
