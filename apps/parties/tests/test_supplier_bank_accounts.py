"""
Comprehensive unit, security, masking, and API tests for SupplierBankAccount.
Covers Phase A requirements:
- IFSC and account number validation (no echoed input in error messages)
- Verification state invariants and dedicated endpoints
- Default-masking in serializers
- Strict least-privilege reveal endpoint and audited break-glass
- Fail-closed audit logging
- Auditable primary-account switching
- Cross-supplier duplicate account detection
"""

from unittest.mock import patch
import pytest
from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import AuditLog, Role, User
from apps.parties.models import (
    Supplier,
    SupplierBankAccount,
    set_primary_supplier_bank_account,
)
from apps.parties.validators import (
    sanitize_beneficiary_name,
    validate_account_number,
    validate_ifsc_code,
)


@pytest.mark.django_db
class TestSupplierBankAccountValidation:
    """Tests for format validation and model invariants."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.supplier = Supplier.objects.create(
            code="SUP-TEST-100",
            name="Alpha Card Solutions",
            payment_terms="30 days",
        )

    def test_valid_ifsc_normalization(self):
        normalized = validate_ifsc_code("  sbin0001234  ")
        assert normalized == "SBIN0001234"

    def test_beneficiary_name_sanitization(self):
        cleaned = sanitize_beneficiary_name("   Zamirzac Tech Solutions Ltd   ")
        assert cleaned == "Zamirzac Tech Solutions Ltd"
        with pytest.raises(ValidationError):
            sanitize_beneficiary_name("   ")
        with pytest.raises(ValidationError):
            sanitize_beneficiary_name("A")

    def test_beneficiary_name_rejects_newlines_and_control_chars(self):
        malicious_inputs = [
            "Alpha Supplies\nFraud Divert",
            "Alpha Supplies\r\nFraud Divert",
            "Alpha Supplies\rFraud",
            "Alpha Supplies\x00Hidden",
            "Alpha\tSupplies\x1fControl",
        ]
        for name in malicious_inputs:
            with pytest.raises(ValidationError) as exc:
                sanitize_beneficiary_name(name)
            assert "newline or control characters" in str(exc.value)
            # Safe message: never echo the raw input string
            assert name not in str(exc.value)

    def test_beneficiary_name_accepts_valid_business_symbols(self):
        valid_names = [
            "M/s. D'Souza & Sons - Kerala Pvt. Ltd.",
            "C&F Logistics (South India) Ltd.",
            "St. Joseph's Printing Press",
        ]
        for name in valid_names:
            assert sanitize_beneficiary_name(name) == name

    def test_invalid_ifsc_rejected_without_echoing_input(self):
        invalid_inputs = ["1234SBIN", "SBIN001", "SBIN000012345", "ABCD1234567"]
        for val in invalid_inputs:
            with pytest.raises(ValidationError) as exc_info:
                validate_ifsc_code(val)
            # Ensure the raw invalid input is never echoed in the exception message
            assert val not in str(exc_info.value)

    def test_valid_account_number_normalization(self):
        cleaned = validate_account_number("  123456789012  ")
        assert cleaned == "123456789012"

    def test_account_number_rejects_non_digits_without_silent_stripping(self):
        # Letters, hyphens, and spaces inside must be rejected, not silently stripped
        invalid_accounts = ["1234A56789", "1234-5678-90", "1234 5678", "12345"]
        for val in invalid_accounts:
            with pytest.raises(ValidationError) as exc_info:
                validate_account_number(val)
            assert val not in str(exc_info.value)

    def test_valid_supplier_bank_account_creation(self):
        account = SupplierBankAccount(
            supplier=self.supplier,
            beneficiary_name="Alpha Card Solutions Pvt Ltd",
            account_number="987654321012",
            ifsc_code="SBIN0001234",
            bank_name="State Bank of India",
            branch_name="Kochi Main",
            account_type="Current",
        )
        account.full_clean()
        account.save()
        assert account.id is not None
        assert account.verification_status == "Unverified"
        assert account.verification_method == "None"

    def test_verification_invariants_unverified(self):
        # Unverified account cannot have a verification method or verified_by
        account = SupplierBankAccount(
            supplier=self.supplier,
            beneficiary_name="Alpha Cards",
            account_number="987654321012",
            ifsc_code="SBIN0001234",
            bank_name="SBI",
            verification_status="Unverified",
            verification_method="Manual Cheque",
        )
        with pytest.raises(ValidationError) as exc:
            account.full_clean()
        assert "verification_method" in exc.value.message_dict

    def test_verification_invariants_verified_requires_user_and_method(self):
        account = SupplierBankAccount(
            supplier=self.supplier,
            beneficiary_name="Alpha Cards",
            account_number="987654321012",
            ifsc_code="SBIN0001234",
            bank_name="SBI",
            verification_status="Verified",
            verification_method="None",
        )
        with pytest.raises(ValidationError):
            account.full_clean()

    def test_verification_invariants_rejected_requires_reason(self):
        account = SupplierBankAccount(
            supplier=self.supplier,
            beneficiary_name="Alpha Cards",
            account_number="987654321012",
            ifsc_code="SBIN0001234",
            bank_name="SBI",
            verification_status="Rejected",
            rejection_reason="",
        )
        with pytest.raises(ValidationError) as exc:
            account.full_clean()
        assert "rejection_reason" in exc.value.message_dict

    def test_cross_supplier_duplicate_account_flagged(self):
        # Supplier A account
        acc1 = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Alpha Cards",
            account_number="112233445566",
            ifsc_code="FDRL0001111",
            bank_name="Federal Bank",
        )
        assert acc1.duplicate_detected is False

        # Supplier B tries to register identical account & IFSC
        supplier_b = Supplier.objects.create(
            code="SUP-TEST-200",
            name="Beta Inks Ltd",
        )
        acc2 = SupplierBankAccount(
            supplier=supplier_b,
            beneficiary_name="Beta Inks Ltd",
            account_number="112233445566",
            ifsc_code="FDRL0001111",
            bank_name="Federal Bank",
        )
        acc2.full_clean()
        acc2.save()
        assert acc2.duplicate_detected is True


@pytest.mark.django_db
class TestPrimaryAccountSwitching:
    """Tests for auditable, atomic primary account switching."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.supplier = Supplier.objects.create(
            code="SUP-TEST-300",
            name="Gamma Plastics",
        )
        self.user = User.objects.create_user(
            email="manager@zamirzac.com",
            name="Finance Lead",
            password="Password123!",
        )
        self.acc1 = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Gamma Primary",
            account_number="111111111111",
            ifsc_code="HDFC0001234",
            bank_name="HDFC Bank",
            is_primary=True,
            verification_status="Verified",
            verification_method="Bank Statement",
            verified_by=self.user,
        )
        self.acc2 = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Gamma Secondary",
            account_number="222222222222",
            ifsc_code="HDFC0001234",
            bank_name="HDFC Bank",
            is_primary=False,
            verification_status="Verified",
            verification_method="Bank Statement",
            verified_by=self.user,
        )

    def test_set_primary_switches_atomically_and_logs_audit(self):
        updated = set_primary_supplier_bank_account(
            supplier_id=self.supplier.id,
            target_account_id=self.acc2.id,
            user=self.user,
        )
        self.acc1.refresh_from_db()
        self.acc2.refresh_from_db()

        assert self.acc1.is_primary is False
        assert self.acc2.is_primary is True
        assert updated.id == self.acc2.id

        # Verify audit entries
        demote_log = AuditLog.objects.filter(
            action="DemotePrimaryBankAccount", record=f"ACC-{self.acc1.id}"
        ).first()
        assert demote_log is not None
        assert "Demoted primary bank account" in demote_log.description

        promote_log = AuditLog.objects.filter(
            action="SetPrimaryBankAccount", record=f"ACC-{self.acc2.id}"
        ).first()
        assert promote_log is not None
        assert "Set bank account ID" in promote_log.description

    def test_inactive_account_cannot_be_set_as_primary(self):
        inactive_acc = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Gamma Inactive",
            account_number="333333333333",
            ifsc_code="HDFC0001234",
            bank_name="HDFC Bank",
            is_active=False,
            is_primary=False,
            verification_status="Verified",
            verification_method="Bank Statement",
            verified_by=self.user,
        )

        with pytest.raises(ValidationError) as exc:
            set_primary_supplier_bank_account(
                supplier_id=self.supplier.id,
                target_account_id=inactive_acc.id,
                user=self.user,
            )
        assert "Cannot designate a deactivated bank account" in str(exc.value)

        self.acc1.refresh_from_db()
        inactive_acc.refresh_from_db()
        assert self.acc1.is_primary is True
        assert inactive_acc.is_primary is False

    def test_unverified_account_cannot_be_set_as_primary(self):
        unverified_acc = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Gamma Unverified",
            account_number="444444444444",
            ifsc_code="HDFC0001234",
            bank_name="HDFC Bank",
            is_active=True,
            is_primary=False,
            verification_status="Unverified",
        )

        with pytest.raises(ValidationError) as exc:
            set_primary_supplier_bank_account(
                supplier_id=self.supplier.id,
                target_account_id=unverified_acc.id,
                user=self.user,
            )
        assert "Cannot designate an unverified bank account" in str(exc.value)

        self.acc1.refresh_from_db()
        assert self.acc1.is_primary is True
        assert unverified_acc.is_primary is False

    def test_unapproved_shared_account_cannot_be_set_as_primary(self):
        shared_acc = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Gamma Shared Unapproved",
            account_number="555555555555",
            ifsc_code="HDFC0001234",
            bank_name="HDFC Bank",
            is_active=True,
            is_primary=False,
            verification_status="Verified",
            verification_method="Bank Statement",
            verified_by=self.user,
            duplicate_detected=True,
            compliance_notes="",
        )

        with pytest.raises(ValidationError) as exc:
            set_primary_supplier_bank_account(
                supplier_id=self.supplier.id,
                target_account_id=shared_acc.id,
                user=self.user,
            )
        assert "Cannot designate an unapproved shared bank account" in str(exc.value)

        self.acc1.refresh_from_db()
        assert self.acc1.is_primary is True
        assert shared_acc.is_primary is False


@pytest.mark.django_db
class TestSupplierBankAccountAPIAndSecurity:
    """API-level tests for masking, permissions, reveal, and verification."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        # Role 1: Normal Purchase Manager (View, Create, Edit, Approve - NO ViewFullBankDetails)
        self.purchase_role = Role.objects.create(
            name="Purchase Manager",
            matrix={
                "Purchase": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": False,
                    "Approve": True,
                    "Export": True,
                    "custom_actions": {
                        "ViewFullBankDetails": False,
                    },
                }
            },
        )
        self.purchase_user = User.objects.create_user(
            email="purchaser@zamirzac.com",
            name="Purchase User",
            password="Password123!",
            role=self.purchase_role,
        )

        # Role 2: Compliance Officer with ViewFullBankDetails
        self.compliance_role = Role.objects.create(
            name="Compliance Officer",
            matrix={
                "Purchase": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": False,
                    "Approve": True,
                    "Export": True,
                    "custom_actions": {
                        "ViewFullBankDetails": True,
                    },
                }
            },
        )
        self.compliance_user = User.objects.create_user(
            email="compliance@zamirzac.com",
            name="Compliance Auditor",
            password="Password123!",
            role=self.compliance_role,
        )

        # Role 3: Create-only User (View, Create - NO Edit, NO Approve)
        self.create_only_role = Role.objects.create(
            name="Create Only Staff",
            matrix={
                "Purchase": {
                    "View": True,
                    "Create": True,
                    "Edit": False,
                    "Delete": False,
                    "Approve": False,
                    "Export": False,
                }
            },
        )
        self.create_only_user = User.objects.create_user(
            email="creator@zamirzac.com",
            name="Junior Clerk",
            password="Password123!",
            role=self.create_only_role,
        )

        # Role 4: Approver User (View, Edit, Approve - distinct from creator)
        self.approver_role = Role.objects.create(
            name="Senior Approver",
            matrix={
                "Purchase": {
                    "View": True,
                    "Create": False,
                    "Edit": True,
                    "Delete": False,
                    "Approve": True,
                    "Export": False,
                }
            },
        )
        self.approver_user = User.objects.create_user(
            email="approver@zamirzac.com",
            name="Senior Controller",
            password="Password123!",
            role=self.approver_role,
        )

        # Superuser
        self.superuser = User.objects.create_superuser(
            email="admin@zamirzac.com",
            name="Super Admin",
            password="Password123!",
        )

        self.supplier = Supplier.objects.create(
            code="SUP-TEST-400",
            name="Delta Tech",
        )
        self.account = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Delta Tech Solutions",
            account_number="987654321098",
            ifsc_code="ICIC0001234",
            bank_name="ICICI Bank",
            branch_name="Ernakulam",
            account_type="Current",
            created_by=self.purchase_user,
        )

    def test_list_and_detail_endpoints_mask_account_number(self):
        self.api_client.force_authenticate(user=self.purchase_user)

        # List endpoint
        res = self.api_client.get("/api/v1/parties/supplier-bank-accounts/")
        assert res.status_code == status.HTTP_200_OK
        data = res.json()["results"] if "results" in res.json() else res.json()
        assert len(data) >= 1
        item = [x for x in data if x["id"] == self.account.id][0]
        assert item["account_number"] == "•••• •••• 1098"
        assert "987654321098" not in str(res.content)

        # Detail endpoint
        res_detail = self.api_client.get(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/"
        )
        assert res_detail.status_code == status.HTTP_200_OK
        assert res_detail.json()["account_number"] == "•••• •••• 1098"

    def test_client_cannot_self_assert_verification_status(self):
        self.api_client.force_authenticate(user=self.purchase_user)
        # Attempt to create an account directly claiming Verified status
        payload = {
            "supplier": self.supplier.id,
            "beneficiary_name": "Self Verified Inc",
            "account_number": "123456789012",
            "ifsc_code": "SBIN0001111",
            "bank_name": "State Bank of India",
            "verification_status": "Verified",
            "verification_method": "Manual Cheque",
        }
        res = self.api_client.post("/api/v1/parties/supplier-bank-accounts/", payload)
        assert res.status_code == status.HTTP_201_CREATED
        # verification_status must remain 'Unverified' because field is read-only
        assert res.json()["verification_status"] == "Unverified"
        assert res.json()["verification_method"] == "None"

    def test_reveal_unauthorized_user_forbidden(self):
        self.api_client.force_authenticate(user=self.purchase_user)
        res = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/reveal/"
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN
        assert (
            AuditLog.objects.filter(action="RevealSensitiveBankDetails").count() == 0
        )

    def test_reveal_superuser_without_justification_forbidden(self):
        self.api_client.force_authenticate(user=self.superuser)
        # Without justification
        res = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/reveal/",
            {},
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN

        # With short justification (< 15 chars)
        res_short = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/reveal/",
            {"justification": "Too short"},
        )
        assert res_short.status_code == status.HTTP_403_FORBIDDEN

    def test_reveal_superuser_with_valid_break_glass_success_and_audited(self):
        self.api_client.force_authenticate(user=self.superuser)
        valid_reason = "Emergency treasury reconciliation for audit review."
        res = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/reveal/",
            {"justification": valid_reason},
        )
        assert res.status_code == status.HTTP_200_OK
        data = res.json()
        assert data["account_number"] == "987654321098"
        assert res["Cache-Control"] == "no-store, no-cache, must-revalidate, private"

        # Verify audit log entry
        audit = AuditLog.objects.filter(
            action="RevealSensitiveBankDetails", record=f"ACC-{self.account.id}"
        ).first()
        assert audit is not None
        assert audit.user == self.superuser
        assert valid_reason in audit.description
        # Critical security check: raw account digits must NOT be in description
        assert "987654321098" not in audit.description

    def test_reveal_authorized_role_success_and_audited(self):
        self.api_client.force_authenticate(user=self.compliance_user)
        res = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/reveal/"
        )
        assert res.status_code == status.HTTP_200_OK
        assert res.json()["account_number"] == "987654321098"

        audit = AuditLog.objects.filter(
            user=self.compliance_user, action="RevealSensitiveBankDetails"
        ).first()
        assert audit is not None
        assert "987654321098" not in audit.description

    def test_reveal_fails_closed_if_audit_logging_fails(self):
        self.api_client.force_authenticate(user=self.compliance_user)

        with patch("apps.parties.views.AuditLog.objects.create") as mock_audit:
            mock_audit.side_effect = RuntimeError("Database audit disk full")
            res = self.api_client.post(
                f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/reveal/"
            )
            # Must fail closed with 500 error and never leak account data
            assert res.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert "987654321098" not in str(res.content)
            assert "Security audit logging failed" in res.json()["error"]

    def test_action_permissions_map_blocks_create_only_users(self):
        """
        Tests Finding A-01: Verifies that a user with only Create permission cannot
        execute set-primary (requires Edit) or verify/reject/approve-shared (requires Approve).
        """
        self.api_client.force_authenticate(user=self.create_only_user)

        # set-primary requires Edit
        res_sp = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/set-primary/"
        )
        assert res_sp.status_code == status.HTTP_403_FORBIDDEN

        # verify requires Approve
        res_v = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/verify/",
            {"method": "Manual Cheque"},
        )
        assert res_v.status_code == status.HTTP_403_FORBIDDEN

        # reject-verification requires Approve
        res_r = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/reject-verification/",
            {"rejection_reason": "IFSC does not match document."},
        )
        assert res_r.status_code == status.HTTP_403_FORBIDDEN

        # approve-shared-account requires Approve
        res_sa = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/approve-shared-account/",
            {"compliance_notes": "Valid justification notes."},
        )
        assert res_sa.status_code == status.HTTP_403_FORBIDDEN

    def test_maker_checker_blocks_creator_from_verifying_own_account(self):
        """
        Tests Finding A-02: Creator cannot verify their own bank account (Separation of Duties).
        """
        # Account was created by self.purchase_user
        self.api_client.force_authenticate(user=self.purchase_user)

        res = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/verify/",
            {"method": "Manual Cheque"},
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN
        assert "Separation of duties violation" in res.json()["error"]

    def test_maker_checker_blocks_creator_from_approving_own_shared_account(self):
        """
        Tests Finding A-02: Creator cannot approve their own shared duplicate account (Dual Control).
        """
        self.account.duplicate_detected = True
        self.account.save(update_fields=["duplicate_detected"])

        self.api_client.force_authenticate(user=self.purchase_user)
        res = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/approve-shared-account/",
            {
                "compliance_notes": "Sister company verified under group entity PAN card."
            },
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN
        assert "Separation of duties violation" in res.json()["error"]

    def test_maker_checker_allows_distinct_approver(self):
        """
        Tests that an authorized distinct approver who did not create the account
        can successfully verify the account.
        """
        # Account created by self.purchase_user; verified by distinct self.approver_user
        self.api_client.force_authenticate(user=self.approver_user)

        res_v = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/verify/",
            {"method": "Manual Cheque"},
        )
        assert res_v.status_code == status.HTTP_200_OK
        assert res_v.json()["verification_status"] == "Verified"
        assert res_v.json()["verification_method"] == "Manual Cheque"

    def test_maker_checker_strictly_blocks_superuser_from_self_verification_and_approval(self):
        """
        Tests that a superuser who created an account is strictly forbidden
        from self-verifying or self-approving the account, even with justification.
        """
        super_account = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Super Direct Account",
            account_number="777777777777",
            ifsc_code="SBIN0001234",
            bank_name="SBI",
            created_by=self.superuser,
            duplicate_detected=True,
        )
        self.api_client.force_authenticate(user=self.superuser)

        # Self-verification attempt -> 403 Forbidden
        res_v = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{super_account.id}/verify/",
            {
                "method": "Manual Cheque",
                "justification": "Emergency deployment self-verification by platform admin.",
            },
        )
        assert res_v.status_code == status.HTTP_403_FORBIDDEN
        assert "Separation of duties violation" in res_v.json()["error"]

        # Self-approval of shared account -> 403 Forbidden
        res_a = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{super_account.id}/approve-shared-account/",
            {
                "compliance_notes": "Emergency admin approval memo for shared bank account.",
                "justification": "Superuser emergency bypass attempt.",
            },
        )
        assert res_a.status_code == status.HTTP_403_FORBIDDEN
        assert "Separation of duties violation" in res_a.json()["error"]

    def test_supplier_reassignment_rejected_on_update(self):
        """
        Tests that attempting to reassign an existing bank account to a different
        supplier via PATCH/PUT is rejected.
        """
        other_supplier = Supplier.objects.create(
            code="SUP-OTHER-99",
            name="Other Vendor Corp",
        )
        self.api_client.force_authenticate(user=self.purchase_user)

        res = self.api_client.patch(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/",
            {"supplier": other_supplier.id},
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        resp_data = res.json()
        assert "supplier" in str(resp_data)
        assert "Reassigning a bank account to a different supplier is prohibited" in str(
            resp_data
        )

    def test_authorized_verify_and_reject_actions_by_distinct_approver(self):
        """
        Verifies and rejects account by distinct approver.
        """
        self.api_client.force_authenticate(user=self.approver_user)

        # Verify action
        res_v = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/verify/",
            {"method": "Manual Cheque"},
        )
        assert res_v.status_code == status.HTTP_200_OK
        assert res_v.json()["verification_status"] == "Verified"
        assert res_v.json()["verification_method"] == "Manual Cheque"

        # Reject action
        res_r = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/reject-verification/",
            {"rejection_reason": "IFSC does not match physical cheque leaf."},
        )
        assert res_r.status_code == status.HTTP_200_OK
        assert res_r.json()["verification_status"] == "Rejected"
        assert (
            res_r.json()["rejection_reason"]
            == "IFSC does not match physical cheque leaf."
        )

    def test_compliance_shared_account_approval_by_distinct_approver(self):
        self.account.duplicate_detected = True
        self.account.save(update_fields=["duplicate_detected"])

        self.api_client.force_authenticate(user=self.approver_user)
        res = self.api_client.post(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/approve-shared-account/",
            {
                "compliance_notes": "Sister company verified under group entity PAN card."
            },
        )
        assert res.status_code == status.HTTP_200_OK
        assert res.json()["duplicate_detected"] is False
        assert (
            "Sister company" in res.json()["compliance_notes"]
        )

    def test_deletion_unauthorized_user_forbidden(self):
        """
        Tests that users without Purchase.Delete permission cannot delete bank accounts.
        """
        # purchase_user has Delete: False
        self.api_client.force_authenticate(user=self.purchase_user)

        res = self.api_client.delete(
            f"/api/v1/parties/supplier-bank-accounts/{self.account.id}/"
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN
        assert SupplierBankAccount.objects.filter(id=self.account.id).exists() is True

    def test_deletion_authorized_user_succeeds_and_creates_audit_log(self):
        """
        Tests that an authorized user can delete a bank account, and that an explicit
        AuditLog record is created atomically with masked account credentials.
        """
        delete_role = Role.objects.create(
            name="Purchase Admin",
            matrix={
                "Purchase": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                    "Approve": True,
                    "Export": True,
                }
            },
        )
        delete_user = User.objects.create_user(
            email="deleter@zamirzac.com",
            name="Delete Authorized User",
            password="Password123!",
            role=delete_role,
        )

        account_id = self.account.id
        self.api_client.force_authenticate(user=delete_user)

        res = self.api_client.delete(
            f"/api/v1/parties/supplier-bank-accounts/{account_id}/"
        )
        assert res.status_code == status.HTTP_204_NO_CONTENT
        assert SupplierBankAccount.objects.filter(id=account_id).exists() is False

        # Verify audit log entry
        audit = AuditLog.objects.filter(
            action="DeleteBankAccount", record=f"ACC-{account_id}"
        ).first()
        assert audit is not None
        assert audit.user == delete_user
        assert audit.module == "Purchase"
        assert "Deleted bank account ID" in audit.description
        assert "987654321098" not in audit.description  # Masked! Never raw
        assert "•••• 1098" in audit.description

    def test_deletion_rolls_back_if_audit_creation_fails(self):
        """
        Tests that if AuditLog creation fails, the database transaction rolls back
        fail-closed, leaving the bank account row intact.
        """
        self.api_client.force_authenticate(user=self.superuser)
        account_id = self.account.id

        with patch("apps.parties.views.AuditLog.objects.create") as mock_audit:
            mock_audit.side_effect = RuntimeError("Audit database connection failed")

            res = self.api_client.delete(
                f"/api/v1/parties/supplier-bank-accounts/{account_id}/"
            )
            assert res.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert "Failed to delete bank account" in res.json()["error"]

        # Deletion must have rolled back
        assert SupplierBankAccount.objects.filter(id=account_id).exists() is True
