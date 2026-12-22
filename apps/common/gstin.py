"""
Indian GSTIN validation, State/UT/Centre decoding, tax regime detection,
and optional external GST lookup API client.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

GSTIN_REGEX = re.compile(
    r"^(?:[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}|99[0-9]{2}[A-Z]{3}[0-9]{5}[A-Z]{2}[0-9A-Z]{1})$"
)
_CHECKSUM_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

INDIAN_STATE_CODES: dict[str, str] = {
    "01": "Jammu & Kashmir",
    "02": "Himachal Pradesh",
    "03": "Punjab",
    "04": "Chandigarh",
    "05": "Uttarakhand",
    "06": "Haryana",
    "07": "Delhi",
    "08": "Rajasthan",
    "09": "Uttar Pradesh",
    "10": "Bihar",
    "11": "Sikkim",
    "12": "Arunachal Pradesh",
    "13": "Nagaland",
    "14": "Manipur",
    "15": "Mizoram",
    "16": "Tripura",
    "17": "Meghalaya",
    "18": "Assam",
    "19": "West Bengal",
    "20": "Jharkhand",
    "21": "Odisha",
    "22": "Chhattisgarh",
    "23": "Madhya Pradesh",
    "24": "Gujarat",
    "25": "Daman & Diu",
    "26": "Dadra & Nagar Haveli and Daman & Diu",
    "27": "Maharashtra",
    "28": "Andhra Pradesh (Old)",
    "29": "Karnataka",
    "30": "Goa",
    "31": "Lakshadweep",
    "32": "Kerala",
    "33": "Tamil Nadu",
    "34": "Puducherry",
    "35": "Andaman & Nicobar Islands",
    "36": "Telangana",
    "37": "Andhra Pradesh",
    "38": "Ladakh",
    "97": "Other Territory",
    "99": "Centre Jurisdiction",
}

UNION_TERRITORY_CODES = {"04", "07", "25", "26", "31", "34", "35", "38"}
CENTRAL_JURISDICTION_CODES = {"97", "99"}

TAXPAYER_ENTITY_CODES: dict[str, str] = {
    "P": "Proprietorship / Individual",
    "C": "Private / Public Company",
    "F": "Partnership / LLP",
    "H": "Hindu Undivided Family (HUF)",
    "T": "Trust",
    "A": "Association of Persons (AOP)",
    "B": "Body of Individuals (BOI)",
    "G": "Government Department (Central / State)",
    "L": "Local Authority",
    "J": "Artificial Juridical Person",
}


def verify_gstin_checksum(gstin: str) -> bool:
    """Validate 15th check digit using official GSTN mod-36 algorithm."""
    code = (gstin or "").strip().upper()
    if len(code) != 15:
        return False
    total = 0
    for idx, ch in enumerate(code[:14]):
        val = _CHECKSUM_CHARS.find(ch)
        if val < 0:
            return False
        factor = 1 if idx % 2 == 0 else 2
        prod = val * factor
        total += (prod // 36) + (prod % 36)
    expected_idx = (36 - (total % 36)) % 36
    return _CHECKSUM_CHARS[expected_idx] == code[14]


def _call_external_gst_api(gstin: str) -> dict[str, Any]:
    """
    Calls an external GST taxpayer lookup API when GST_LOOKUP_API_URL &
    GST_LOOKUP_API_KEY are configured in settings / .env.
    Supported URL forms:
      - Template URL with '{gstin}' and/or '{api_key}'
        (e.g. https://sheet.gstincheck.co.in/check/{api_key}/{gstin})
      - Query param ending with '=' (appends gstin)
      - Base URL (appends '/{gstin}')
    """
    api_url = (getattr(settings, "GST_LOOKUP_API_URL", "") or "").strip()
    api_key = (getattr(settings, "GST_LOOKUP_API_KEY", "") or "").strip()
    if not api_url or not api_key:
        return {"configured": False, "status": "not_configured"}

    cache_key = f"gstin_ext_v1:{gstin}"
    try:
        cached = cache.get(cache_key)
        if isinstance(cached, dict) and cached.get("status") == "ok":
            return cached
    except Exception:
        pass

    url = api_url
    key_embedded = "{api_key}" in url
    if key_embedded:
        url = url.replace("{api_key}", quote(api_key, safe=""))
    if "{gstin}" in url:
        url = url.replace("{gstin}", quote(gstin, safe=""))
    elif url.endswith("="):
        url = f"{url}{quote(gstin, safe='')}"
    else:
        url = f"{url.rstrip('/')}/{quote(gstin, safe='')}"

    headers = {
        "Accept": "application/json",
        "User-Agent": "ZamirzacERP/1.0",
    }
    if not key_embedded:
        headers["Authorization"] = f"Bearer {api_key}"
        headers["x-api-key"] = api_key

    try:
        req = Request(url, headers=headers, method="GET")
        with urlopen(req, timeout=8) as resp:
            status_code = getattr(resp, "status", 200)
            if status_code != 200:
                return {
                    "configured": True,
                    "status": "error",
                    "message": f"GST API returned HTTP {status_code}",
                }
            raw = json.loads(resp.read().decode("utf-8"))

        if isinstance(raw, dict) and (raw.get("flag") is False or raw.get("error") is True):
            return {
                "configured": True,
                "status": "error",
                "message": str(raw.get("message") or raw.get("error_msg") or "GSTIN lookup failed."),
            }

        payload = raw
        if isinstance(raw, dict):
            if isinstance(raw.get("data"), dict):
                payload = raw["data"]
            elif isinstance(raw.get("taxpayerInfo"), dict):
                payload = raw["taxpayerInfo"]
        if not isinstance(payload, dict):
            return {"configured": True, "status": "error", "message": "Unexpected GST API response format."}

        pradr = payload.get("pradr") if isinstance(payload.get("pradr"), dict) else {}
        addr_obj = pradr.get("addr") if isinstance(pradr.get("addr"), dict) else {}
        addr_parts = [
            addr_obj.get("bno"),
            addr_obj.get("bnm"),
            addr_obj.get("flno"),
            addr_obj.get("st"),
            addr_obj.get("loc"),
            addr_obj.get("dst"),
            addr_obj.get("stcd"),
            addr_obj.get("pncd"),
        ]
        resolved_addr = (
            payload.get("address")
            or pradr.get("adr")
            or ", ".join(str(p).strip() for p in addr_parts if p and str(p).strip())
        )
        legal_name = payload.get("lgnm") or payload.get("legal_name") or payload.get("legalName") or ""
        trade_name = payload.get("tradeNam") or payload.get("trade_name") or payload.get("tradeName") or ""

        res_dict = {
            "configured": True,
            "status": "ok",
            "legal_name": legal_name,
            "trade_name": trade_name,
            "name": trade_name or legal_name,
            "gst_status": payload.get("sts") or payload.get("status") or "",
            "taxpayer_type": payload.get("dty") or payload.get("taxpayer_type") or "",
            "registration_date": payload.get("rgdt") or "",
            "address": resolved_addr,
            "city": addr_obj.get("dst") or addr_obj.get("loc") or payload.get("city") or "",
        }
        try:
            cache.set(cache_key, res_dict, timeout=3600)
        except Exception:
            pass
        return res_dict
    except (HTTPError, URLError) as exc:
        logger.warning("External GST lookup HTTP error for %s: %s", gstin, exc)
        return {"configured": True, "status": "error", "message": str(exc)}
    except Exception as exc:
        logger.warning("External GST lookup failed for %s: %s", gstin, exc)
        return {"configured": True, "status": "error", "message": str(exc)}


def inspect_gstin(
    gstin: str,
    *,
    company_state_code: str = "32",
    fetch_remote: bool | str = False,
) -> dict[str, Any]:
    """
    Parses a 15-character Indian GSTIN offline (and optionally via configured API) to determine:
      - Valid format & mod-36 checksum
      - Registered State / Union Territory / Central jurisdiction
      - Tax regime vs company's own state (Intrastate CGST+SGST vs Interstate IGST vs UTGST vs Central)
      - PAN & Taxpayer entity type (Proprietor, Company, Firm, Government, etc.)
    """
    cleaned = (gstin or "").strip().upper()
    valid_fmt = bool(GSTIN_REGEX.match(cleaned))
    checksum_ok = verify_gstin_checksum(cleaned) if valid_fmt else False

    state_code = cleaned[:2] if len(cleaned) >= 2 and cleaned[:2].isdigit() else ""
    state_name = INDIAN_STATE_CODES.get(state_code, "Unknown")
    pan = cleaned[2:12] if len(cleaned) >= 12 else ""
    entity_code = pan[3] if len(pan) >= 4 else ""
    entity_type = TAXPAYER_ENTITY_CODES.get(entity_code, "Other")

    is_ut = state_code in UNION_TERRITORY_CODES
    is_central_code = state_code in CENTRAL_JURISDICTION_CODES or entity_code == "G"
    comp_code = (company_state_code or "32").strip().zfill(2)

    if not state_code or state_code not in INDIAN_STATE_CODES:
        tax_regime = "Unknown State Code"
        gst_split = "Verify GSTIN"
        scope = "unknown"
    elif state_code in CENTRAL_JURISDICTION_CODES:
        tax_regime = "Central Jurisdiction (IGST / Centre)"
        gst_split = "Central Authority (IGST)"
        scope = "central"
    elif state_code == comp_code:
        if is_ut:
            tax_regime = "Intrastate Union Territory (CGST + UTGST)"
            gst_split = "50% Central (CGST) + 50% UT (UTGST)"
        else:
            tax_regime = "Intrastate / Same State (CGST + SGST)"
            gst_split = "50% Central (CGST) + 50% State (SGST)"
        scope = "intrastate"
    else:
        tax_regime = "Interstate (IGST)"
        gst_split = "100% Central Integrated Tax (IGST)"
        scope = "interstate"

    api_configured = bool(
        (getattr(settings, "GST_LOOKUP_API_URL", "") or "").strip()
        and (getattr(settings, "GST_LOOKUP_API_KEY", "") or "").strip()
    )
    should_call_remote = (fetch_remote is True and valid_fmt) or (
        fetch_remote == "auto" and valid_fmt and checksum_ok and api_configured
    )
    remote = _call_external_gst_api(cleaned) if should_call_remote else {"configured": api_configured}
    jurisdiction_type = (
        "Central"
        if state_code in CENTRAL_JURISDICTION_CODES
        else "Union Territory"
        if is_ut
        else "State"
        if state_code in INDIAN_STATE_CODES
        else "Unknown"
    )
    is_same_state = (state_code == comp_code) if (state_code and state_code not in CENTRAL_JURISDICTION_CODES) else False
    supply_label = (
        "Intrastate (CGST + SGST)"
        if (is_same_state and not is_ut)
        else "Intrastate UT (CGST + UTGST)"
        if (is_same_state and is_ut)
        else "Central Jurisdiction (IGST)"
        if jurisdiction_type == "Central"
        else "Interstate (IGST)"
        if state_code in INDIAN_STATE_CODES
        else "Invalid State Code"
    )
    remote_ok = isinstance(remote, dict) and remote.get("status") == "ok"
    remote_result = (
        {
            "legal_name": remote.get("legal_name", ""),
            "trade_name": remote.get("trade_name", ""),
            "address": remote.get("address", ""),
            "city": remote.get("city", ""),
            "state": state_name,
            "status": remote.get("gst_status", ""),
        }
        if remote_ok
        else None
    )
    remote_error = remote.get("message") if isinstance(remote, dict) and remote.get("status") == "error" else None
    error_msg = None
    if len(cleaned) == 15:
        if not valid_fmt:
            error_msg = "Invalid 15-character GSTIN format."
        elif not checksum_ok:
            error_msg = "GSTIN check digit (15th char) failed verification."

    return {
        "gstin": cleaned,
        "valid_format": valid_fmt,
        "checksum_valid": checksum_ok,
        "valid_checksum": checksum_ok,
        "error": error_msg,
        "state_code": state_code,
        "state_name": state_name,
        "company_state_code": comp_code,
        "is_union_territory": is_ut,
        "is_central_department": is_central_code,
        "is_same_state": is_same_state,
        "jurisdiction_type": jurisdiction_type,
        "scope": scope,
        "tax_regime": tax_regime,
        "supply_label": supply_label,
        "gst_split": gst_split,
        "pan": pan,
        "entity_code": entity_code,
        "entity_type": entity_type,
        "name": remote_result["trade_name"] or remote_result["legal_name"] if remote_result else "",
        "address": remote_result["address"] if remote_result else "",
        "api_configured": api_configured,
        "remote_attempted": bool(should_call_remote),
        "remote_result": remote_result,
        "remote_error": remote_error,
        "api_lookup": remote,
    }
