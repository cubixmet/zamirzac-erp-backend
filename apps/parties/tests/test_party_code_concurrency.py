"""
Tests for concurrent-safe Customer and Supplier code generation via PartySequence.
Verifies format adherence, sequence continuity, gap skipping, and thread-concurrency safety.
"""

from concurrent.futures import ThreadPoolExecutor
import pytest
from django.db import connection
from rest_framework.test import APIClient

from apps.core.models import Role, User
from apps.parties.models import Customer, PartySequence


@pytest.mark.django_db(transaction=True)
class TestPartyCodeConcurrency:
    """Test suite for concurrent customer and supplier code allocation."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.api_client = APIClient()

        self.role = Role.objects.create(
            name="Party Manager",
            matrix={
                "CRM": {"View": True, "Create": True, "Edit": True, "Delete": True},
                "Purchase": {"View": True, "Create": True, "Edit": True, "Delete": True},
            },
        )
        self.user = User.objects.create_user(
            email="partyadmin@zamirzac.com",
            name="Party Administrator",
            password="SecurePassword123!",
            role=self.role,
        )
        self.api_client.force_authenticate(user=self.user)

    def test_customer_code_formatting_and_continuity(self):
        """Verifies customer code follows CUST-0001 format and increments sequentially."""
        Customer.objects.create(name="Alpha Institute")
        from apps.parties.serializers import CustomerSerializer
        ser1 = CustomerSerializer(data={"name": "Beta Higher Secondary"})
        assert ser1.is_valid(), ser1.errors
        cust1 = ser1.save()

        ser2 = CustomerSerializer(data={"name": "Gamma Academy"})
        assert ser2.is_valid(), ser2.errors
        cust2 = ser2.save()

        assert cust1.code.startswith("CUST-")
        assert cust2.code.startswith("CUST-")
        num1 = int(cust1.code.split("-")[1])
        num2 = int(cust2.code.split("-")[1])
        assert num2 == num1 + 1

    def test_supplier_code_formatting_and_continuity(self):
        """Verifies supplier code follows SUP-001 format and increments sequentially."""
        from apps.parties.serializers import SupplierSerializer
        ser1 = SupplierSerializer(data={"name": "Delta Polymer Corp"})
        assert ser1.is_valid(), ser1.errors
        sup1 = ser1.save()

        ser2 = SupplierSerializer(data={"name": "Epsilon Inks Ltd"})
        assert ser2.is_valid(), ser2.errors
        sup2 = ser2.save()

        assert sup1.code.startswith("SUP-")
        assert sup2.code.startswith("SUP-")
        num1 = int(sup1.code.split("-")[1])
        num2 = int(sup2.code.split("-")[1])
        assert num2 == num1 + 1

    def test_gap_skipping_over_existing_records(self):
        """
        Verifies that if manual or pre-existing records occupy nearby code values,
        PartySequence safely detects the conflict and advances past it without errors.
        """
        # Pre-create CUST-0050 directly in database
        Customer.objects.create(code="CUST-0050", name="Zeta Pre-existing")

        # Manually fast-forward sequence to 49
        seq, _ = PartySequence.objects.get_or_create(prefix="CUST")
        seq.last_number = 49
        seq.save()

        from apps.parties.serializers import CustomerSerializer
        ser = CustomerSerializer(data={"name": "Eta New School"})
        assert ser.is_valid(), ser.errors
        cust = ser.save()

        # Must skip 50 and allocate 51
        assert cust.code == "CUST-0051"

    def test_concurrent_customer_creation(self):
        """
        Executes concurrent customer creations across multiple threads.
        Verifies zero unique constraint collisions and that all generated codes are distinct.
        """
        num_threads = 4
        created_codes = []
        errors = []

        def create_customer(idx):
            try:
                if connection.vendor == "sqlite":
                    with connection.cursor() as cursor:
                        cursor.execute("PRAGMA busy_timeout = 15000;")
                from apps.parties.serializers import CustomerSerializer
                ser = CustomerSerializer(data={"name": f"Concurrent Customer {idx}"})
                if ser.is_valid():
                    cust = ser.save()
                    return cust.code
                return None
            except Exception as e:
                errors.append(str(e))
                return None
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [executor.submit(create_customer, i) for i in range(num_threads)]
            for f in futures:
                code = f.result()
                if code:
                    created_codes.append(code)

        assert len(errors) == 0, f"Encountered concurrency errors: {errors}"
        assert len(created_codes) == num_threads
        # All generated codes must be strictly unique
        assert len(set(created_codes)) == num_threads

    def test_concurrent_supplier_creation(self):
        """
        Executes concurrent supplier creations across multiple threads.
        Verifies zero unique constraint collisions and that all generated codes are distinct.
        """
        num_threads = 4
        created_codes = []
        errors = []

        def create_supplier(idx):
            try:
                if connection.vendor == "sqlite":
                    with connection.cursor() as cursor:
                        cursor.execute("PRAGMA busy_timeout = 15000;")
                from apps.parties.serializers import SupplierSerializer
                ser = SupplierSerializer(data={"name": f"Concurrent Supplier {idx}"})
                if ser.is_valid():
                    sup = ser.save()
                    return sup.code
                return None
            except Exception as e:
                errors.append(str(e))
                return None
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=num_threads) as executor:
            futures = [executor.submit(create_supplier, i) for i in range(num_threads)]
            for f in futures:
                code = f.result()
                if code:
                    created_codes.append(code)

        assert len(errors) == 0, f"Encountered concurrency errors: {errors}"
        assert len(created_codes) == num_threads
        # All generated codes must be strictly unique
        assert len(set(created_codes)) == num_threads
