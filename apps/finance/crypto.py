"""
Beneficiary Cryptography, Authenticated Encryption, and Blind Indexing Engine.
Phase B Step B2: Bank Payment File Management Security.

Provides:
- AES-256-GCM authenticated encryption with 96-bit (12-byte) random nonces.
- Additional Authenticated Data (AAD) bound to (batch_item_id, purchase_bill_id).
- Keyed HMAC-SHA256 blind indexing for duplicate account detection.
- Versioned key ring parsing from environment variables.
- Strict fail-closed error handling with sanitized, non-leaking exception messages.
- Safe masking helpers.
- Snapshot persistence bound to database row IDs.
- Controlled export payload builder for verified payment instructions.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from typing import TYPE_CHECKING, Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

if TYPE_CHECKING:
    from apps.finance.models import PaymentBatchItem


# ==============================================================================
# Security Exceptions (Sanitized - Never expose keys, ciphertexts, or plaintexts)
# ==============================================================================


class CryptoError(Exception):
    """Base exception for all financial cryptography errors."""


class CryptoConfigurationError(CryptoError):
    """Raised when encryption or HMAC secret keys are missing, malformed, or invalid length."""


class KeyVersionNotFoundError(CryptoError):
    """Raised when an encrypted payload references an unknown or retired key version."""


class DecryptionIntegrityError(CryptoError):
    """Raised when ciphertext authentication tag, nonce, or AAD verification fails."""


# ==============================================================================
# Secret Configuration & Key Ring Management
# ==============================================================================

ENV_ENCRYPTION_KEYS = "PAYMENT_BENEFICIARY_ENCRYPTION_KEYS"
ENV_ACTIVE_KEY_VERSION = "PAYMENT_BENEFICIARY_ACTIVE_KEY_VERSION"
ENV_HMAC_KEY = "PAYMENT_BENEFICIARY_HMAC_KEY"

KEY_BYTE_LENGTH = 32  # 256 bits for AES-256 and HMAC-SHA256
NONCE_BYTE_LENGTH = 12  # 96 bits standard for AES-GCM


def _decode_key_bytes(raw_key: str, key_label: str) -> bytes:
    """
    Decodes a key string from 64-character hexadecimal or 44-character base64.
    Fails closed if the decoded result is not exactly 32 bytes (256 bits).
    """
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise CryptoConfigurationError(
            f"Secret key for '{key_label}' is empty or invalid type."
        )

    cleaned = raw_key.strip()
    key_bytes: bytes | None = None

    # Check hex encoding (64 characters for 32 bytes)
    if len(cleaned) == 64:
        try:
            key_bytes = bytes.fromhex(cleaned)
        except ValueError:
            key_bytes = None

    # Check base64 encoding fallback
    if key_bytes is None:
        try:
            decoded = base64.b64decode(cleaned, validate=True)
            if len(decoded) == KEY_BYTE_LENGTH:
                key_bytes = decoded
        except Exception:
            key_bytes = None

    if key_bytes is None or len(key_bytes) != KEY_BYTE_LENGTH:
        raise CryptoConfigurationError(
            f"Secret key for '{key_label}' must decode to exactly {KEY_BYTE_LENGTH} bytes (256 bits)."
        )

    return key_bytes


def get_encryption_key_ring(
    env_override: dict[str, str] | None = None,
) -> dict[str, bytes]:
    """
    Loads and validates the AES-256-GCM key ring from PAYMENT_BENEFICIARY_ENCRYPTION_KEYS.
    Expected format: JSON object mapping version strings to 64-hex or base64 keys.
    Example: {"v1": "64_hex_chars...", "v2": "64_hex_chars..."}
    """
    raw_env = (
        env_override.get(ENV_ENCRYPTION_KEYS)
        if env_override is not None
        else os.getenv(ENV_ENCRYPTION_KEYS)
    )

    if not raw_env or not raw_env.strip():
        raise CryptoConfigurationError(
            f"Required environment variable '{ENV_ENCRYPTION_KEYS}' is not set or empty."
        )

    try:
        parsed = json.loads(raw_env.strip())
    except Exception as exc:
        raise CryptoConfigurationError(
            f"Environment variable '{ENV_ENCRYPTION_KEYS}' must be valid JSON."
        ) from exc

    if not isinstance(parsed, dict) or not parsed:
        raise CryptoConfigurationError(
            f"Environment variable '{ENV_ENCRYPTION_KEYS}' must be a non-empty JSON object."
        )

    key_ring: dict[str, bytes] = {}
    for version_tag, key_str in parsed.items():
        if not isinstance(version_tag, str) or not version_tag.strip():
            raise CryptoConfigurationError("Key ring versions must be non-empty strings.")
        ver = version_tag.strip()
        key_bytes = _decode_key_bytes(key_str, f"version:{ver}")
        key_ring[ver] = key_bytes

    return key_ring


def get_active_encryption_key(
    env_override: dict[str, str] | None = None,
) -> tuple[str, bytes]:
    """
    Returns the active (version, 32-byte key) for new encryptions.
    Defaults to PAYMENT_BENEFICIARY_ACTIVE_KEY_VERSION, or the highest lexicographical version tag.
    """
    key_ring = get_encryption_key_ring(env_override)

    active_ver = (
        env_override.get(ENV_ACTIVE_KEY_VERSION)
        if env_override is not None
        else os.getenv(ENV_ACTIVE_KEY_VERSION)
    )

    if active_ver and active_ver.strip():
        ver = active_ver.strip()
        if ver not in key_ring:
            raise CryptoConfigurationError(
                f"Configured active key version '{ver}' does not exist in key ring."
            )
        return ver, key_ring[ver]

    # Default to highest version (e.g. 'v2' > 'v1')
    highest_ver = sorted(key_ring.keys())[-1]
    return highest_ver, key_ring[highest_ver]


def get_hmac_key(env_override: dict[str, str] | None = None) -> bytes:
    """
    Loads and validates the separate 32-byte secret key for HMAC-SHA256 blind indexing.
    Reads from PAYMENT_BENEFICIARY_HMAC_KEY.
    """
    raw_env = (
        env_override.get(ENV_HMAC_KEY)
        if env_override is not None
        else os.getenv(ENV_HMAC_KEY)
    )

    if not raw_env or not raw_env.strip():
        raise CryptoConfigurationError(
            f"Required environment variable '{ENV_HMAC_KEY}' is not set or empty."
        )

    return _decode_key_bytes(raw_env, "HMAC blind index key")


# ==============================================================================
# Normalization & Masking Utilities
# ==============================================================================


def normalize_account_number(account_number: str) -> str:
    """
    Normalizes a bank account number by stripping whitespace, uppercase formatting,
    and removing non-alphanumeric punctuation.
    """
    if not account_number or not isinstance(account_number, str):
        return ""
    # Strip spaces, hyphens, and whitespace
    cleaned = re.sub(r"[\s\-]", "", account_number).strip().upper()
    return cleaned


def mask_account_number(account_number: str) -> str:
    """
    Returns a safe, standardized display mask for bank account numbers (e.g. •••• •••• 1234).
    """
    norm = normalize_account_number(account_number)
    if not norm:
        return ""
    if len(norm) <= 4:
        return "••••"
    return f"•••• •••• {norm[-4:]}"


# ==============================================================================
# HMAC-SHA256 Blind Indexing
# ==============================================================================


def compute_account_blind_index(
    account_number: str,
    key_override: bytes | None = None,
    env_override: dict[str, str] | None = None,
) -> str:
    """
    Generates a deterministic 64-hex-character blind index for fast exact-match lookups
    and duplicate detection without storing or querying plaintext account numbers.
    Uses HMAC-SHA256 with a dedicated secret key.
    """
    normalized = normalize_account_number(account_number)
    if not normalized:
        return ""

    key = key_override or get_hmac_key(env_override)
    digest = hmac.new(
        key,
        normalized.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest


# ==============================================================================
# AAD (Additional Authenticated Data) Binding
# ==============================================================================


def build_beneficiary_aad(batch_item_id: int, bill_id: int) -> bytes:
    """
    Constructs a deterministic, immutable AAD byte sequence bound to the database
    identifiers of the payment batch item and the purchase bill.
    Prevents ciphertext transplant attacks across database rows.
    """
    if not isinstance(batch_item_id, int) or batch_item_id <= 0:
        raise ValueError("batch_item_id must be a positive integer.")
    if not isinstance(bill_id, int) or bill_id <= 0:
        raise ValueError("bill_id must be a positive integer.")

    return f"batch_item:{batch_item_id}:bill:{bill_id}".encode("utf-8")


# ==============================================================================
# AES-256-GCM Encryption & Decryption
# ==============================================================================


def encrypt_beneficiary_account(
    account_number: str,
    aad: bytes,
    key_ring: dict[str, bytes] | None = None,
    active_version: str | None = None,
    env_override: dict[str, str] | None = None,
) -> str:
    """
    Encrypts a beneficiary account number using authenticated AES-256-GCM.
    Generates a unique 96-bit (12-byte) cryptographically secure random nonce per invocation.

    Output format:
        v{version}:{nonce_hex}:{ciphertext_with_tag_hex}
    """
    normalized = normalize_account_number(account_number)
    if not normalized:
        raise ValueError("Cannot encrypt an empty account number.")
    if not aad or not isinstance(aad, bytes):
        raise ValueError("AAD must be non-empty bytes.")

    if key_ring is None:
        version_tag, key_bytes = get_active_encryption_key(env_override)
    else:
        version_tag = active_version or sorted(key_ring.keys())[-1]
        if version_tag not in key_ring:
            raise CryptoConfigurationError(
                f"Version '{version_tag}' not found in provided key ring."
            )
        key_bytes = key_ring[version_tag]

    # Generate 12-byte cryptographically secure random nonce
    nonce = os.urandom(NONCE_BYTE_LENGTH)

    aesgcm = AESGCM(key_bytes)
    ciphertext_with_tag = aesgcm.encrypt(nonce, normalized.encode("utf-8"), aad)

    return f"{version_tag}:{nonce.hex()}:{ciphertext_with_tag.hex()}"


def decrypt_beneficiary_account(
    encrypted_payload: str,
    aad: bytes,
    key_ring: dict[str, bytes] | None = None,
    env_override: dict[str, str] | None = None,
) -> str:
    """
    Decrypts and verifies an authenticated AES-256-GCM beneficiary account payload.
    Fails closed if the authentication tag, nonce, AAD, or key is invalid.
    """
    if not encrypted_payload or not isinstance(encrypted_payload, str):
        raise DecryptionIntegrityError("Encrypted payload is empty or invalid type.")
    if not aad or not isinstance(aad, bytes):
        raise DecryptionIntegrityError("AAD must be non-empty bytes.")

    parts = encrypted_payload.strip().split(":")
    if len(parts) != 3:
        raise DecryptionIntegrityError(
            "Encrypted payload structure is malformed. Expected format: 'version:nonce:ciphertext'."
        )

    version_tag, nonce_hex, ct_hex = parts

    ring = key_ring or get_encryption_key_ring(env_override)
    if version_tag not in ring:
        raise KeyVersionNotFoundError(
            f"Key version '{version_tag}' not found in active encryption key ring."
        )

    key_bytes = ring[version_tag]

    try:
        nonce = bytes.fromhex(nonce_hex)
        ciphertext_with_tag = bytes.fromhex(ct_hex)
    except Exception as exc:
        raise DecryptionIntegrityError("Failed to decode hexadecimal ciphertext or nonce.") from exc

    if len(nonce) != NONCE_BYTE_LENGTH:
        raise DecryptionIntegrityError(
            f"Invalid nonce length ({len(nonce)} bytes). Expected {NONCE_BYTE_LENGTH} bytes."
        )

    aesgcm = AESGCM(key_bytes)
    try:
        plaintext_bytes = aesgcm.decrypt(nonce, ciphertext_with_tag, aad)
        return plaintext_bytes.decode("utf-8")
    except InvalidTag as exc:
        raise DecryptionIntegrityError(
            "Ciphertext authentication tag verification failed. Payload may be tampered or AAD mismatch."
        ) from exc
    except Exception as exc:
        raise DecryptionIntegrityError("Decryption operation failed.") from exc


# ==============================================================================
# Transaction-Bound Snapshot Helper
# ==============================================================================


def snapshot_item_beneficiary(
    item: PaymentBatchItem,
    raw_account_number: str,
    beneficiary_name: str,
    ifsc_code: str,
    commit: bool = True,
    env_override: dict[str, str] | None = None,
) -> None:
    """
    Populates and encrypts snapshot beneficiary details onto a PaymentBatchItem.
    Enforces that the item must already have an integer primary key and purchase_bill_id
    to ensure the AAD is permanently bound to the correct database row.
    """
    if not item.id or not isinstance(item.id, int):
        raise ValueError(
            "PaymentBatchItem must be persisted in database (have valid ID) before snapshot encryption."
        )
    if not item.purchase_bill_id:
        raise ValueError("PaymentBatchItem must reference a valid purchase_bill.")

    aad = build_beneficiary_aad(item.id, item.purchase_bill_id)

    item.snapshot_beneficiary_name = (beneficiary_name or "").strip()
    item.snapshot_ifsc_code = (ifsc_code or "").strip().upper()
    item.snapshot_account_number_masked = mask_account_number(raw_account_number)
    item.snapshot_account_number_hash = compute_account_blind_index(
        raw_account_number, env_override=env_override
    )
    item.snapshot_account_number_encrypted = encrypt_beneficiary_account(
        raw_account_number, aad=aad, env_override=env_override
    )

    if commit:
        item.save(
            update_fields=[
                "snapshot_beneficiary_name",
                "snapshot_ifsc_code",
                "snapshot_account_number_masked",
                "snapshot_account_number_hash",
                "snapshot_account_number_encrypted",
                "updated_at",
            ]
        )


# ==============================================================================
# Controlled Export Payload Builder (Internal Component for Step B2)
# ==============================================================================


def build_payment_item_export_payload(
    item: PaymentBatchItem,
    env_override: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Internal, controlled decryption helper that extracts verified bank payment parameters
    from a stored PaymentBatchItem for bank gateway file formatting.
    Guarantees that:
    1. AAD is validated against database item.id and item.purchase_bill_id.
    2. Decryption fails closed if ciphertext is altered or key is unavailable.
    3. No raw credentials or secret keys are logged.
    """
    if not item.snapshot_account_number_encrypted:
        raise DecryptionIntegrityError(
            f"PaymentBatchItem #{item.id} has no encrypted account snapshot."
        )

    aad = build_beneficiary_aad(item.id, item.purchase_bill_id)
    decrypted_account = decrypt_beneficiary_account(
        item.snapshot_account_number_encrypted,
        aad=aad,
        env_override=env_override,
    )

    return {
        "instruction_reference": item.instruction_reference,
        "batch_number": item.batch.batch_number,
        "purchase_bill_code": item.purchase_bill.code,
        "beneficiary_name": item.snapshot_beneficiary_name,
        "account_number": decrypted_account,
        "ifsc_code": item.snapshot_ifsc_code,
        "amount": str(item.amount),
        "payment_method": item.batch.payment_method,
    }
