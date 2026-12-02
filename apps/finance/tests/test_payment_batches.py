"""
Unit and database constraint tests for Phase B Step B1:
PaymentBatch and PaymentBatchItem models in Zamirzac Solutions ERP.

Verifies:
- Model instantiation, defaults, and string representations
- Sequential batch number generation via FinanceSequence
- Positive amount check constraints and non-negative batch total constraints
- Model clean() validation for bill balance, supplier alignment, and partial payments
- Option 1 (Full-Bill Exclusive Reservation) UniqueConstraint behavior across lifecycle statuses
- Releasing statuses (Failed, Rejected, Cancelled) releasing the reservation
- Retaining statuses (Pending, Exported, Processing, Unknown, Paid) holding the reservation
- Bank UTR uniqueness constraint
- PROTECT foreign key deletion integrity
"""

from decimal import Decimal
import uuid

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError

from apps.finance.models import Account, BankAccount, PaymentBatch, PaymentBatchItem
from apps.parties.models import Supplier, SupplierBankAccount
from apps.purchases.models import PurchaseBill


@pytest.mark.django_db
class TestPaymentBatchAndItemModels:
    """Test suite for PaymentBatch and PaymentBatchItem models and constraints."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        # 1. Company Bank Account with GL Account
        self.bank_gl = Account.objects.create(
            code="1120-HDFC",
            name="HDFC Current Account GL",
            account_type="Assets",
            is_group=False,
        )
        self.company_bank = BankAccount.objects.create(
            name="HDFC Operations Current Account",
            bank_name="HDFC Bank",
            account_number="50200012345678",
            ifsc_code="HDFC0001234",
            branch_name="Calicut Main",
            gl_account=self.bank_gl,
            is_active=True,
        )

        # 2. Supplier
        self.supplier = Supplier.objects.create(
            code="SUP-TEST-101",
            name="Apex Engineering Supplies",
            state="Kerala",
            state_code="32",
        )

        # 3. Supplier Bank Account
        self.supplier_bank = SupplierBankAccount.objects.create(
            supplier=self.supplier,
            beneficiary_name="Apex Engineering Supplies",
            account_number="987654321098",
            ifsc_code="SBIN0001234",
            bank_name="State Bank of India",
            is_primary=True,
            is_active=True,
        )

        # 4. Standard Purchase Bill (fully unpaid)
        self.bill = PurchaseBill.objects.create(
            code="BILL-TEST-001",
            supplier=self.supplier,
            bill_date="2026-10-12",
            due_date="2026-11-12",
            stage="Posted",
            payment_status="Pending",
            gross_amount=Decimal("10000.00"),
            taxable_amount=Decimal("10000.00"),
            total_amount=Decimal("10000.00"),
            paid_amount=Decimal("0.00"),
            balance_amount=Decimal("10000.00"),
        )

    def test_payment_batch_instantiation_and_defaults(self):
        """Verifies default values, fields, and string representation of PaymentBatch."""
        batch = PaymentBatch.objects.create(
            batch_number="PAY-2026-0001",
            company_bank_account=self.company_bank,
        )
        assert batch.status == "Draft"
        assert batch.payment_method == "NEFT"
        assert batch.total_amount == Decimal("0.00")
        assert batch.item_count == 0
        assert batch.export_count == 0
        assert str(batch) == "PAY-2026-0001 (Draft) - 0.00"

    def test_payment_batch_sequential_number_generation(self):
        """Verifies next_batch_number() delegates to FinanceSequence cleanly."""
        code1 = PaymentBatch.next_batch_number()
        code2 = PaymentBatch.next_batch_number()
        assert code1.startswith("PAY-")
        assert code2.startswith("PAY-")
        assert code1 != code2

    def test_payment_batch_recalculate_totals(self):
        """Verifies recalculate_totals() aggregates active items and excludes Rejected/Cancelled."""
        batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )

        # Create Bill 2
        bill2 = PurchaseBill.objects.create(
            code="BILL-TEST-002",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Posted",
            total_amount=Decimal("5000.00"),
            paid_amount=Decimal("0.00"),
            balance_amount=Decimal("5000.00"),
        )

        # Active Item
        PaymentBatchItem.objects.create(
            batch=batch,
            purchase_bill=self.bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("10000.00"),
            status="Pending",
        )
        # Cancelled Item
        PaymentBatchItem.objects.create(
            batch=batch,
            purchase_bill=bill2,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("5000.00"),
            status="Cancelled",
        )

        batch.recalculate_totals()
        assert batch.item_count == 1
        assert batch.total_amount == Decimal("10000.00")

    def test_check_constraint_batch_total_and_count_non_negative(self):
        """Verifies check constraints enforce non-negative total_amount and item_count on PaymentBatch."""
        with pytest.raises(IntegrityError):
            PaymentBatch.objects.create(
                batch_number=PaymentBatch.next_batch_number(),
                company_bank_account=self.company_bank,
                total_amount=Decimal("-10.00"),
            )

    def test_check_constraint_payment_item_positive_amount(self):
        """Verifies check constraint enforces amount > 0.00 on PaymentBatchItem at database level."""
        batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )

        # Zero amount
        with transaction.atomic():
            with pytest.raises(IntegrityError):
                PaymentBatchItem.objects.create(
                    batch=batch,
                    instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
                    purchase_bill=self.bill,
                    supplier=self.supplier,
                    supplier_bank_account=self.supplier_bank,
                    amount=Decimal("0.00"),
                )

        # Negative amount
        with transaction.atomic():
            with pytest.raises(IntegrityError):
                PaymentBatchItem.objects.create(
                    batch=batch,
                    instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
                    purchase_bill=self.bill,
                    supplier=self.supplier,
                    supplier_bank_account=self.supplier_bank,
                    amount=Decimal("-100.00"),
                )

    def test_payment_batch_item_clean_validation(self):
        """Verifies model clean() enforces business invariants."""
        batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )

        # 1. Amount exceeding bill remaining balance
        item_excess = PaymentBatchItem(
            batch=batch,
            purchase_bill=self.bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("15000.00"),  # Bill balance is 10000.00
        )
        with pytest.raises(ValidationError) as exc:
            item_excess.clean()
        assert "cannot exceed remaining bill balance" in str(exc.value)

        # 2. Fully paid bill
        self.bill.payment_status = "Paid"
        self.bill.paid_amount = Decimal("10000.00")
        self.bill.balance_amount = Decimal("0.00")
        self.bill.save()

        item_paid = PaymentBatchItem(
            batch=batch,
            purchase_bill=self.bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("500.00"),
        )
        with pytest.raises(ValidationError) as exc:
            item_paid.clean()
        assert "already fully paid" in str(exc.value)

        # 3. Supplier mismatch
        supplier2 = Supplier.objects.create(code="SUP-TEST-102", name="Beta Corp")
        item_mismatch = PaymentBatchItem(
            batch=batch,
            purchase_bill=self.bill,
            supplier=supplier2,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("5000.00"),
        )
        with pytest.raises(ValidationError) as exc:
            item_mismatch.clean()
        assert "must match purchase bill supplier" in str(exc.value)

    def test_partial_bill_reservation_allows_remaining_balance(self):
        """
        Mandatory Safeguard 1:
        For a bill with an existing partial payment, balance_amount < total_amount.
        The reserved item must represent the remaining payable balance (balance_amount).
        """
        partial_bill = PurchaseBill.objects.create(
            code="BILL-PARTIAL-001",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Posted",
            payment_status="Partial",
            gross_amount=Decimal("10000.00"),
            total_amount=Decimal("10000.00"),
            paid_amount=Decimal("4000.00"),
            balance_amount=Decimal("6000.00"),
        )

        batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )

        # Clean succeeds when amount equals remaining payable balance
        item = PaymentBatchItem(
            batch=batch,
            purchase_bill=partial_bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("6000.00"),
        )
        item.clean()
        item.save()
        assert item.pk is not None
        assert item.amount == Decimal("6000.00")

        # Exceeding remaining balance fails clean
        item_excess = PaymentBatchItem(
            batch=batch,
            purchase_bill=partial_bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("6000.01"),
        )
        with pytest.raises(ValidationError):
            item_excess.clean()

    def test_option_1_unique_constraint_blocks_concurrent_active_reservations(self):
        """
        Option 1: Full-Bill Exclusive Reservation.
        Database UniqueConstraint blocks a second item for a bill when the existing item
        is in Pending, Exported, Processing, Unknown, or Paid status.
        """
        batch1 = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )
        batch2 = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )

        # Initial reservation in Pending status
        PaymentBatchItem.objects.create(
            batch=batch1,
            instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
            purchase_bill=self.bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("10000.00"),
            status="Pending",
        )

        # Attempt duplicate reservation in batch2 across retaining statuses
        for retaining_status in ["Pending", "Exported", "Processing", "Unknown", "Paid"]:
            with transaction.atomic():
                with pytest.raises(IntegrityError):
                    PaymentBatchItem.objects.create(
                        batch=batch2,
                        instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
                        purchase_bill=self.bill,
                        supplier=self.supplier,
                        supplier_bank_account=self.supplier_bank,
                        amount=Decimal("10000.00"),
                        status=retaining_status,
                    )

    def test_releasing_statuses_allow_new_reservation_for_bill(self):
        """
        Releasing statuses (Failed, Rejected, Cancelled) do NOT retain the exclusive reservation.
        A new reservation item CAN be created once the prior item is in a releasing state.
        """
        batch1 = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )
        batch2 = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )

        for releasing_status in ["Failed", "Rejected", "Cancelled"]:
            # Create item in releasing status
            item1 = PaymentBatchItem.objects.create(
                batch=batch1,
                instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
                purchase_bill=self.bill,
                supplier=self.supplier,
                supplier_bank_account=self.supplier_bank,
                amount=Decimal("10000.00"),
                status=releasing_status,
            )

            # New active item in batch2 succeeds without IntegrityError
            item2 = PaymentBatchItem.objects.create(
                batch=batch2,
                instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
                purchase_bill=self.bill,
                supplier=self.supplier,
                supplier_bank_account=self.supplier_bank,
                amount=Decimal("10000.00"),
                status="Pending",
            )
            assert item2.pk is not None

            # Clean up for next loop iteration
            item1.delete()
            item2.delete()

    def test_unknown_status_strictly_retains_reservation(self):
        """
        Unknown clearinghouse outcome strictly retains the reservation.
        The bill remains frozen and cannot be reserved in any other item.
        """
        batch1 = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )
        batch2 = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )

        PaymentBatchItem.objects.create(
            batch=batch1,
            instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
            purchase_bill=self.bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("10000.00"),
            status="Unknown",
        )

        with pytest.raises(IntegrityError):
            PaymentBatchItem.objects.create(
                batch=batch2,
                instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
                purchase_bill=self.bill,
                supplier=self.supplier,
                supplier_bank_account=self.supplier_bank,
                amount=Decimal("10000.00"),
                status="Pending",
            )

    def test_paid_status_permanently_blocks_new_reservation(self):
        """
        Once an item is Paid, the database unique constraint permanently blocks
        any subsequent item from being created for the same PurchaseBill.
        """
        batch1 = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )
        batch2 = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )

        PaymentBatchItem.objects.create(
            batch=batch1,
            instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
            purchase_bill=self.bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("10000.00"),
            status="Paid",
            bank_utr_number="UTR-2026-SETTLED-01",
        )

        with pytest.raises(IntegrityError):
            PaymentBatchItem.objects.create(
                batch=batch2,
                instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
                purchase_bill=self.bill,
                supplier=self.supplier,
                supplier_bank_account=self.supplier_bank,
                amount=Decimal("10000.00"),
                status="Pending",
            )

    def test_bank_utr_uniqueness_constraint(self):
        """
        UniqueConstraint on bank_utr_number prevents duplicate UTR entries
        while allowing multiple items with blank UTRs.
        """
        batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )

        bill2 = PurchaseBill.objects.create(
            code="BILL-TEST-003",
            supplier=self.supplier,
            bill_date="2026-10-12",
            stage="Posted",
            total_amount=Decimal("2000.00"),
            paid_amount=Decimal("0.00"),
            balance_amount=Decimal("2000.00"),
        )

        # 1. Multiple items with blank bank_utr_number are allowed
        item1 = PaymentBatchItem.objects.create(
            batch=batch,
            instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
            purchase_bill=self.bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("10000.00"),
            bank_utr_number="",
        )
        item2 = PaymentBatchItem.objects.create(
            batch=batch,
            instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
            purchase_bill=bill2,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("2000.00"),
            bank_utr_number="",
        )
        assert item1.pk is not None and item2.pk is not None

        # 2. Setting same non-empty UTR raises IntegrityError
        item1.bank_utr_number = "HDFCN26101234567"
        item1.save()

        item2.bank_utr_number = "HDFCN26101234567"
        with transaction.atomic():
            with pytest.raises(IntegrityError):
                item2.save()

    def test_protected_foreign_key_deletion_integrity(self):
        """
        Verifies on_delete=models.PROTECT prevents accidental deletion of:
        - PurchaseBill
        - Supplier
        - SupplierBankAccount
        - PaymentBatch
        - BankAccount
        when referenced by payment records.
        """
        batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )
        PaymentBatchItem.objects.create(
            batch=batch,
            instruction_reference=f"INS-{uuid.uuid4().hex[:12]}",
            purchase_bill=self.bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("10000.00"),
        )

        # Cannot delete bill
        with pytest.raises(ProtectedError):
            self.bill.delete()

        # Cannot delete supplier
        with pytest.raises(ProtectedError):
            self.supplier.delete()

        # Cannot delete supplier bank account
        with pytest.raises(ProtectedError):
            self.supplier_bank.delete()

        # Cannot delete payment batch
        with pytest.raises(ProtectedError):
            batch.delete()

        # Cannot delete company bank account
        with pytest.raises(ProtectedError):
            self.company_bank.delete()

    def test_auto_generated_instruction_reference(self):
        """Verifies instruction_reference is auto-generated if omitted."""
        batch = PaymentBatch.objects.create(
            batch_number=PaymentBatch.next_batch_number(),
            company_bank_account=self.company_bank,
        )
        item = PaymentBatchItem.objects.create(
            batch=batch,
            purchase_bill=self.bill,
            supplier=self.supplier,
            supplier_bank_account=self.supplier_bank,
            amount=Decimal("10000.00"),
        )
        assert item.instruction_reference.startswith("INS-")
        assert len(item.instruction_reference) > 8
