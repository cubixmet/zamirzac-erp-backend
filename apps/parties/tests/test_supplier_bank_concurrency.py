"""
Concurrency and transaction-safety tests for SupplierBankAccount.
Documents explicitly:
- Atomicity and rollback guarantees verified under test database (SQLite in-memory).
- Multi-threaded row locking (select_for_update) and partial unique constraint concurrency
  which strictly require a live PostgreSQL instance for full verification.
"""

import pytest
from django.db import IntegrityError, transaction

from apps.core.models import AuditLog, User
from apps.parties.models import (
    Supplier,
    SupplierBankAccount,
    set_primary_supplier_bank_account,
)


@pytest.mark.django_db(transaction=True)
class TestSupplierBankConcurrencyAndAtomicity:
    """
    Validates transactional boundaries, atomic primary account switching,
    and rollback safety.
    """

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.supplier = Supplier.objects.create(
            code="SUP-CONC-001",
            name="Apex Materials Ltd",
        )
        self.user = User.objects.create_user(
            email="lead@zamirzac.com",
            name="Lead Accountant",
            password="Password123!",
        )
        self.acc1 = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Apex Primary",
            account_number="123456789012",
            ifsc_code="SBIN0001234",
            bank_name="SBI",
            is_primary=True,
            verification_status="Verified",
            verification_method="Bank Statement",
            verified_by=self.user,
        )
        self.acc2 = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Apex Secondary",
            account_number="987654321098",
            ifsc_code="SBIN0001234",
            bank_name="SBI",
            is_primary=False,
            verification_status="Verified",
            verification_method="Bank Statement",
            verified_by=self.user,
        )

    def test_primary_switch_atomicity_and_audit_completeness(self):
        """
        Tests that setting a primary account updates both accounts and writes both
        audit logs atomically.
        """
        initial_log_count = AuditLog.objects.count()

        updated = set_primary_supplier_bank_account(
            supplier_id=self.supplier.id,
            target_account_id=self.acc2.id,
            user=self.user,
        )

        self.acc1.refresh_from_db()
        self.acc2.refresh_from_db()

        assert updated.id == self.acc2.id
        assert self.acc1.is_primary is False
        assert self.acc2.is_primary is True
        # Both demote and promote must create audit entries
        assert AuditLog.objects.count() == initial_log_count + 2

    def test_unverified_account_rejected_as_primary(self):
        """
        Ensures an unverified bank account cannot be promoted to primary.
        """
        unverified = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Apex Unverified",
            account_number="112233445566",
            ifsc_code="SBIN0001234",
            bank_name="SBI",
            is_primary=False,
            verification_status="Unverified",
        )
        from django.core.exceptions import ValidationError

        with pytest.raises(ValidationError) as exc:
            set_primary_supplier_bank_account(
                supplier_id=self.supplier.id,
                target_account_id=unverified.id,
                user=self.user,
            )
        assert "Cannot designate an unverified bank account" in str(exc.value)

    def test_unapproved_duplicate_account_rejected_as_primary(self):
        """
        Ensures a cross-supplier duplicate account cannot be promoted to primary
        without compliance notes/approval.
        """
        dup_account = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Apex Shared Unapproved",
            account_number="998877665544",
            ifsc_code="SBIN0001234",
            bank_name="SBI",
            is_primary=False,
            verification_status="Verified",
            verification_method="Bank Statement",
            verified_by=self.user,
            duplicate_detected=True,
            compliance_notes="",
        )
        from django.core.exceptions import ValidationError

        with pytest.raises(ValidationError) as exc:
            set_primary_supplier_bank_account(
                supplier_id=self.supplier.id,
                target_account_id=dup_account.id,
                user=self.user,
            )
        assert "Cannot designate an unapproved shared bank account" in str(exc.value)

    def test_rollback_on_failed_primary_switch(self):
        """
        Tests that if an error occurs mid-operation (e.g. invalid target account),
        the transaction rolls back cleanly and the original primary remains intact.
        """
        with pytest.raises(SupplierBankAccount.DoesNotExist):
            set_primary_supplier_bank_account(
                supplier_id=self.supplier.id,
                target_account_id=999999,  # Non-existent target
                user=self.user,
            )

        self.acc1.refresh_from_db()
        self.acc2.refresh_from_db()

        # Acc1 must still be primary
        assert self.acc1.is_primary is True
        assert self.acc2.is_primary is False

    def test_duplicate_active_account_ifsc_rejected(self):
        """
        Validates the unique_active_supplier_account_ifsc constraint.
        Attempting to register the same account number and IFSC under the same supplier
        must raise an IntegrityError.
        """
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                SupplierBankAccount.objects.create(
                    supplier=self.supplier,
                    beneficiary_name="Duplicate Attempt",
                    account_number="123456789012",  # Identical to acc1
                    ifsc_code="SBIN0001234",
                    bank_name="SBI",
                    is_active=True,
                )

    def test_unique_primary_constraint_enforced_at_database_level(self):
        """
        Validates the unique_active_primary_supplier_bank_account constraint.
        Direct database insert bypassing set_primary_supplier_bank_account must fail.
        """
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                SupplierBankAccount.objects.create(
                    supplier=self.supplier,
                    beneficiary_name="Illegal Concurrent Primary",
                    account_number="555555555555",
                    ifsc_code="SBIN0001234",
                    bank_name="SBI",
                    is_primary=True,  # acc1 is already primary!
                    is_active=True,
                )

    def test_postgres_advisory_lock_key_determinism(self):
        """
        Verifies that compute_bank_credential_lock_key returns deterministic 64-bit signed
        integers within PostgreSQL bigint range (-2^63 to 2^63 - 1).
        """
        from apps.parties.models import compute_bank_credential_lock_key

        k1 = compute_bank_credential_lock_key("123456789012", "SBIN0001234")
        k2 = compute_bank_credential_lock_key("  123456789012  ", "sbin0001234")
        k3 = compute_bank_credential_lock_key("987654321098", "SBIN0001234")

        assert isinstance(k1, int)
        assert k1 == k2  # Normalized inputs yield identical lock key
        assert k1 != k3
        assert -(2**63) <= k1 < 2**63
