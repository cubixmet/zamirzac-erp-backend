"""
Banking data validation and sanitization utilities for Zamirzac Solutions ERP.
Enforces Indian banking format standards (RBI IFSC specification, account number syntax).
Protects against information disclosure: never echoes invalid user input in error messages.
"""

import re
from django.core.exceptions import ValidationError

# Indian Financial System Code (IFSC) regex:
# 4 alphabetic characters, followed by '0', followed by 6 alphanumeric characters.
IFSC_REGEX = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")


def validate_ifsc_code(value: str) -> str:
    """
    Validates and normalizes Indian IFSC code.
    Trims outer whitespace and forces uppercase.
    Rejects malformed strings without echoing sensitive input in error messages.
    """
    if not value:
        raise ValidationError("IFSC code is required.")

    cleaned = str(value).strip().upper()

    if len(cleaned) != 11:
        raise ValidationError("IFSC code must be exactly 11 characters long.")

    if not IFSC_REGEX.match(cleaned):
        raise ValidationError(
            "Invalid IFSC code format. IFSC must be 4 letters, followed by '0', "
            "followed by 6 alphanumeric characters (e.g. SBIN0001234)."
        )

    return cleaned


def validate_account_number(value: str) -> str:
    """
    Validates and normalizes bank account numbers.
    Trims outer whitespace only. Rejects non-numeric characters without silent stripping.
    Enforces standard Indian bank account length (9 to 18 digits).
    Never echoes user input in error messages.
    """
    if not value:
        raise ValidationError("Bank account number is required.")

    cleaned = str(value).strip()

    if not cleaned.isdigit():
        raise ValidationError("Account number must contain only numeric digits (0-9).")

    if not (9 <= len(cleaned) <= 18):
        raise ValidationError("Account number must contain between 9 and 18 digits.")

    return cleaned


def sanitize_beneficiary_name(value: str) -> str:
    """
    Sanitizes beneficiary name.
    Trims outer whitespace and enforces length and character safety constraints.
    Rejects newlines, carriage returns, and ASCII control characters (0-31, 127).
    Never echoes invalid input in error messages.
    """
    if not value:
        raise ValidationError("Beneficiary name is required.")

    cleaned = str(value).strip()

    if len(cleaned) < 2:
        raise ValidationError("Beneficiary name must contain at least 2 characters.")

    if len(cleaned) > 200:
        raise ValidationError("Beneficiary name cannot exceed 200 characters.")

    # Reject newlines, carriage returns, and control characters (ASCII 0-31 and 127)
    if any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise ValidationError(
            "Beneficiary name must not contain newline or control characters."
        )

    return cleaned
