"""
Comprehensive unit, security, and cryptographic tests for Phase B Step B2:
Beneficiary Account Encryption, Blind Indexing & Data Security.

Verifies:
- Authenticated AES-256-GCM encryption/decryption round-trip
- Nonce uniqueness across repeated encryptions of the same plaintext
- Tampered ciphertext and authentication tag detection (fail-closed)
- Row-bound AAD verification (tamper / cross-item transplant prevention)
- Missing, malformed, or invalid key length fail-closed behavior
- Deterministic HMAC-SHA256 blind indexing for normalized account numbers
- Key differentiation across distinct counterparty accounts
- Strict separation between encryption keys and HMAC blind index keys
- Multi-version key ring management and backward-compatible rotation
- Serializer non-disclosure and masking verification
- Non-exposure of plaintext account numbers or secret keys in exception messages
- Controlled export payload builder operation
"""

from decimal import Decimal
import json
import secrets

import pytest

from apps.finance.crypto import (
    CryptoConfigurationError,
    DecryptionIntegrityError,
    KeyVersionNotFoundError,
    build_beneficiary_aad,
    build_payment_item_export_payload,
    compute_account_blind_index,
    decrypt_beneficiary_account,
    encrypt_beneficiary_account,
    get_active_encryption_key,
    get_encryption_key_ring,
    get_hmac_key,
    mask_account_number,
    snapshot_item_beneficiary,
)
from apps.finance.models import Account, BankAccount, PaymentBatch, PaymentBatchItem
from apps.finance.serializers import PaymentBatchItemSerializer, PaymentBatchSerializer
from apps.parties.models import Supplier, SupplierBankAccount
from apps.purchases.models import PurchaseBill

# Synthetic, test-only 32-byte keys for isolated unit testing
TEST_KEY_V1_HEX = secrets.token_hex(32)
TEST_KEY_V2_HEX = secrets.token_hex(32)
TEST_HMAC_KEY_HEX = secrets.token_hex(32)

SYNTHETIC_ENV = {
    "PAYMENT_BENEFICIARY_ENCRYPTION_KEYS": json.dumps({
        "v1": TEST_KEY_V1_HEX,
        "v2": TEST_KEY_V2_HEX,
    }),
    "PAYMENT_BENEFICIARY_ACTIVE_KEY_VERSION": "v2",
    "PAYMENT_BENEFICIARY_HMAC_KEY": TEST_HMAC_KEY_HEX,
}


@pytest.mark.django_db
class TestBeneficiaryCryptographySecurity:
    """Security test suite for AES-256-GCM authenticated encryption and HMAC blind indexing."""

    def test_encryption_decryption_round_trip(self):
        """Verifies authenticated AES-256-GCM encryption and decryption round-trip."""
        raw_account = "98765432109876"
        aad = build_beneficiary_aad(batch_item_id=101, bill_id=505)

        ciphertext_payload = encrypt_beneficiary_account(
            account_number=raw_account,
            aad=aad,
            env_override=SYNTHETIC_ENV,
        )

        assert isinstance(ciphertext_payload, str)
        assert ciphertext_payload.startswith("v2:")  # Uses active v2
        assert raw_account not in ciphertext_payload  # Never plaintext

        decrypted = decrypt_beneficiary_account(
            encrypted_payload=ciphertext_payload,
            aad=aad,
            env_override=SYNTHETIC_ENV,
        )
        assert decrypted == raw_account

    def test_repeated_encryption_generates_unique_nonces(self):
        """
        Verifies that repeated encryptions of identical plaintext produce
        completely different ciphertexts and distinct random 96-bit nonces.
        """
        raw_account = "112233445566"
        aad = build_beneficiary_aad(batch_item_id=1, bill_id=1)

        payload_1 = encrypt_beneficiary_account(raw_account, aad=aad, env_override=SYNTHETIC_ENV)
        payload_2 = encrypt_beneficiary_account(raw_account, aad=aad, env_override=SYNTHETIC_ENV)

        assert payload_1 != payload_2

        _, nonce_1, ct_1 = payload_1.split(":")
        _, nonce_2, ct_2 = payload_2.split(":")

        assert nonce_1 != nonce_2
        assert ct_1 != ct_2
        assert len(bytes.fromhex(nonce_1)) == 12
        assert len(bytes.fromhex(nonce_2)) == 12

    def test_tampered_ciphertext_or_tag_is_rejected(self):
        """Verifies that altering a single byte of ciphertext or auth tag raises DecryptionIntegrityError."""
        raw_account = "554433221100"
        aad = build_beneficiary_aad(batch_item_id=1, bill_id=1)

        payload = encrypt_beneficiary_account(raw_account, aad=aad, env_override=SYNTHETIC_ENV)
        version, nonce_hex, ct_hex = payload.split(":")

        # Tamper last byte of ciphertext/tag
        ct_bytes = bytearray.fromhex(ct_hex)
        ct_bytes[-1] ^= 0xFF
        tampered_payload = f"{version}:{nonce_hex}:{ct_bytes.hex()}"

        with pytest.raises(DecryptionIntegrityError):
            decrypt_beneficiary_account(tampered_payload, aad=aad, env_override=SYNTHETIC_ENV)

    def test_mismatched_aad_is_rejected(self):
        """
        Verifies that decrypting with incorrect AAD (e.g. cross-item transplant attack)
        fails closed with DecryptionIntegrityError.
        """
        raw_account = "123456789012"
        legitimate_aad = build_beneficiary_aad(batch_item_id=10, bill_id=20)
        malicious_aad = build_beneficiary_aad(batch_item_id=99, bill_id=20)

        payload = encrypt_beneficiary_account(raw_account, aad=legitimate_aad, env_override=SYNTHETIC_ENV)

        with pytest.raises(DecryptionIntegrityError):
            decrypt_beneficiary_account(payload, aad=malicious_aad, env_override=SYNTHETIC_ENV)

    def test_missing_or_malformed_encryption_keys_fail_safely(self):
        """Verifies fail-closed behavior on missing or corrupted key configurations."""
        # 1. Missing environment variable
        with pytest.raises(CryptoConfigurationError):
            get_encryption_key_ring(env_override={})

        # 2. Malformed JSON
        with pytest.raises(CryptoConfigurationError):
            get_encryption_key_ring(env_override={"PAYMENT_BENEFICIARY_ENCRYPTION_KEYS": "not-json"})

        # 3. Invalid key length (e.g. 16 bytes instead of 32)
        short_key_env = {
            "PAYMENT_BENEFICIARY_ENCRYPTION_KEYS": json.dumps({"v1": secrets.token_hex(16)})
        }
        with pytest.raises(CryptoConfigurationError):
            get_encryption_key_ring(env_override=short_key_env)

    def test_unknown_key_version_fails_safely(self):
        """Verifies that an unknown version tag raises KeyVersionNotFoundError."""
        aad = build_beneficiary_aad(1, 1)
        fake_payload = f"v999:{secrets.token_hex(12)}:{secrets.token_hex(32)}"

        with pytest.raises(KeyVersionNotFoundError):
            decrypt_beneficiary_account(fake_payload, aad=aad, env_override=SYNTHETIC_ENV)

    def test_multi_version_key_rotation_compatibility(self):
        """
        Verifies that items encrypted under older key versions (e.g. v1) remain decryptable
        after an active key version rotation to v2.
        """
        raw_account = "998877665544"
        aad = build_beneficiary_aad(batch_item_id=5, bill_id=15)

        key_ring = get_encryption_key_ring(SYNTHETIC_ENV)

        # Encrypt explicitly under v1
        payload_v1 = encrypt_beneficiary_account(
            raw_account,
            aad=aad,
            key_ring=key_ring,
            active_version="v1",
        )
        assert payload_v1.startswith("v1:")

        # Decrypt using standard engine where v2 is active
        decrypted = decrypt_beneficiary_account(payload_v1, aad=aad, env_override=SYNTHETIC_ENV)
        assert decrypted == raw_account

    def test_blind_index_determinism_for_normalized_accounts(self):
        """Verifies deterministic blind index generation regardless of format variations."""
        index1 = compute_account_blind_index("  123456789012  ", env_override=SYNTHETIC_ENV)
        index2 = compute_account_blind_index("1234-5678-9012", env_override=SYNTHETIC_ENV)
        index3 = compute_account_blind_index("1234 5678 9012", env_override=SYNTHETIC_ENV)
        index4 = compute_account_blind_index("123456789012", env_override=SYNTHETIC_ENV)

        assert index1 == index2 == index3 == index4
        assert len(index1) == 64  # SHA-256 hex digest length

    def test_different_accounts_produce_different_blind_indexes(self):
        """Verifies that distinct counterparty accounts produce distinct blind indexes."""
        idx_a = compute_account_blind_index("111122223333", env_override=SYNTHETIC_ENV)
        idx_b = compute_account_blind_index("999988887777", env_override=SYNTHETIC_ENV)
        assert idx_a != idx_b

    def test_hmac_key_separation_from_encryption_keys(self):
        """
        Verifies strict separation between encryption keys and HMAC keys.
        HMAC key cannot be used as an encryption key ring and vice versa.
        """
        encryption_key = get_active_encryption_key(SYNTHETIC_ENV)[1]
        hmac_key = get_hmac_key(SYNTHETIC_ENV)

        assert encryption_key != hmac_key

        # Using encryption key for HMAC produces a different index
        idx_standard = compute_account_blind_index("12345", env_override=SYNTHETIC_ENV)
        idx_divergent = compute_account_blind_index("12345", key_override=encryption_key)
        assert idx_standard != idx_divergent

    def test_mask_account_number_utility(self):
        """Verifies account number masking behavior."""
        assert mask_account_number("987654321098") == "•••• •••• 1098"
        assert mask_account_number("1234") == "••••"
        assert mask_account_number("") == ""

    def test_exceptions_do_not_leak_plaintext_or_keys(self):
        """Verifies that exceptions raised by crypto routines never leak plaintexts or keys."""
        secret_account = "CONFIDENTIAL_ACCOUNT_9999"
        aad = build_beneficiary_aad(1, 1)

        # Corrupt key
        bad_env = {"PAYMENT_BENEFICIARY_ENCRYPTION_KEYS": '{"v1": "invalid-hex"}'}
        with pytest.raises(CryptoConfigurationError) as exc_info:
            encrypt_beneficiary_account(secret_account, aad=aad, env_override=bad_env)

        error_message = str(exc_info.value)
        assert secret_account not in error_message
        assert TEST_KEY_V1_HEX not in error_message


@pytest.mark.django_db
class TestBeneficiarySnapshotAndSerialization:
    """Tests for transaction-bound snapshot helper, serializer non-disclosure, and export payload builder."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.bank_gl = Account.objects.create(
            code="1120-TEST",
            name="Bank GL",
            account_type="Assets",
            is_group=False,
        )
        self.company_bank = BankAccount.objects.create(
            name="HDFC Operations",
            bank_name="HDFC Bank",
            account_number="50200099887766",
            ifsc_code="HDFC0001234",
            gl_account=self.bank_gl,
            is_active=True,
        )
        self.supplier = Supplier.objects.create(
            code="SUP-TEST-202",
            name="Zenith Components Ltd",
        )
        self.supplier_bank = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Zenith Components Ltd",
            account_number="987654321012",
            ifsc_code="SBIN0004321",
            bank_name="SBI",
            is_primary=True,
            is_active=True,
        )
        self.bill = PurchaseBill.objects.create(
            code="BILL-TEST-202",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Posted",
            payment_status="Pending",
            total_amount=Decimal("25000.00"),
            paid_amount=Decimal("0.00"),
            balance_amount=Decimal("25000.00"),
        )
        self.batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )

    def test_snapshot_requires_persisted_item_id(self):
        """Verifies snapshot helper rejects unsaved items to guarantee stable AAD database binding."""
        unsaved_item = PaymentBatchItem(
            batch=self.batch,
            purchase_bill=self.bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("25000.00"),
        )
        with pytest.raises(ValueError) as exc:
            snapshot_item_beneficiary(
                unsaved_item,
                raw_account_number="987654321012",
                beneficiary_name="Zenith Components Ltd",
                ifsc_code="SBIN0004321",
                env_override=SYNTHETIC_ENV,
            )
        assert "must be persisted in database" in str(exc.value)

    def test_persisted_item_snapshot_and_controlled_export_payload(self):
        """
        Verifies full workflow:
        1. Create persisted item.
        2. Snapshot beneficiary details with AES-256-GCM and HMAC blind index.
        3. Verify serializer exposes masked data only (never raw ciphertext or plaintext).
        4. Verify controlled export payload builder decrypts correctly.
        """
        raw_account = "987654321012"
        beneficiary_name = "Zenith Components Ltd"
        ifsc_code = "SBIN0004321"

        # 1. Create persisted item
        item = PaymentBatchItem.objects.create(
            batch=self.batch,
            purchase_bill=self.bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("25000.00"),
        )

        # 2. Snapshot
        snapshot_item_beneficiary(
            item=item,
            raw_account_number=raw_account,
            beneficiary_name=beneficiary_name,
            ifsc_code=ifsc_code,
            commit=True,
            env_override=SYNTHETIC_ENV,
        )

        item.refresh_from_db()
        assert item.snapshot_account_number_masked == "•••• •••• 1012"
        assert item.snapshot_account_number_hash == compute_account_blind_index(
            raw_account, env_override=SYNTHETIC_ENV
        )
        assert item.snapshot_account_number_encrypted.startswith("v2:")
        assert raw_account not in item.snapshot_account_number_encrypted

        # 3. Serializer Non-Disclosure Verification
        serializer = PaymentBatchItemSerializer(instance=item)
        data = serializer.data

        # Masked value is exposed
        assert data["snapshot_account_number_masked"] == "•••• •••• 1012"
        assert data["snapshot_beneficiary_name"] == beneficiary_name
        assert data["snapshot_ifsc_code"] == ifsc_code

        # Ciphertext, blind index, and raw plaintext MUST NOT be in serializer output
        assert "snapshot_account_number_encrypted" not in data
        assert "snapshot_account_number_hash" not in data
        assert "account_number" not in data
        assert raw_account not in str(data)

        # Batch serializer also nested without disclosure
        batch_serializer = PaymentBatchSerializer(instance=self.batch)
        batch_data = batch_serializer.data
        assert raw_account not in str(batch_data)

        # 4. Controlled Export Payload Builder
        payload = build_payment_item_export_payload(item=item, env_override=SYNTHETIC_ENV)
        assert payload["account_number"] == raw_account
        assert payload["beneficiary_name"] == beneficiary_name
        assert payload["ifsc_code"] == ifsc_code
        assert payload["amount"] == "25000.00"
        assert payload["batch_number"] == self.batch.batch_number
        assert payload["purchase_bill_code"] == self.bill.code
