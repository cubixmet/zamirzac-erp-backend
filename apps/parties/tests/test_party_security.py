"""Regression tests for Parties API query-parameter validation."""

import pytest
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.models import Role
from apps.parties.models import Supplier, SupplierBankAccount

User = get_user_model()


@pytest.mark.django_db
def test_supplier_bank_accounts_safe_supplier_query_param():
    role = Role.objects.create(
        name="Purchase Viewer",
        matrix={"Purchase": {"View": True}},
    )
    user = User.objects.create_user(
        email="purchview@zamirzac.com",
        name="Purchase Viewer",
        password="StrongPassword123!",
        role=role,
    )
    sup_a = Supplier.objects.create(code="SUP-Q1", name="Supplier A")
    sup_b = Supplier.objects.create(code="SUP-Q2", name="Supplier B")
    SupplierBankAccount.objects.create(
        supplier=sup_a,
        beneficiary_name="Supplier A",
        bank_name="Federal Bank",
        account_number="1234567890",
        ifsc_code="FDRL0001234",
    )
    SupplierBankAccount.objects.create(
        supplier=sup_b,
        beneficiary_name="Supplier B",
        bank_name="SBI",
        account_number="9876543210",
        ifsc_code="SBIN0001234",
    )

    client = APIClient()
    client.force_authenticate(user=user)

    bad = client.get("/api/v1/parties/supplier-bank-accounts/?supplier=not-an-int")
    assert bad.status_code == status.HTTP_200_OK
    assert bad.json()["results"] == []

    good = client.get(f"/api/v1/parties/supplier-bank-accounts/?supplier={sup_a.id}")
    assert good.status_code == status.HTTP_200_OK
    results = good.json()["results"]
    assert len(results) == 1
    assert results[0]["supplier"] == sup_a.id
