"""Security and RBAC regression tests for Manufacturing Production Orders."""

from datetime import date
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Branch, Role
from apps.manufacturing.models import ProductionOrder

User = get_user_model()


@pytest.mark.django_db
def test_complete_production_order_requires_manufacturing_edit_permission():
    branch = Branch.objects.create(code="MFG-BR", name="Production Plant")
    cat = Category.objects.create(name="Mfg Cards", slug="mfg-cards")
    uom = UnitOfMeasure.objects.create(code="Nos", name="Numbers")
    item = Item.objects.create(
        code="MFG-FG-1",
        name="Printed Card",
        item_type="Finished Good",
        category=cat,
        uom=uom,
    )
    order = ProductionOrder.objects.create(
        code="PRD-RBAC-1",
        batch_number="B-RBAC-01",
        product=item,
        branch=branch,
        planned_quantity=Decimal("100.0000"),
        order_date=date(2026, 11, 1),
        status="In Production",
    )

    # Role with View + Create on Manufacturing (no Edit) must be rejected (403)
    creator_only_role = Role.objects.create(
        name="Mfg Creator Only",
        matrix={"Manufacturing": {"View": True, "Create": True, "Edit": False}},
    )
    creator_user = User.objects.create_user(
        email="mfgcreate@zamirzac.com",
        name="Mfg Creator",
        password="StrongPassword123!",
        role=creator_only_role,
    )
    c1 = APIClient()
    c1.force_authenticate(user=creator_user)
    res_denied = c1.post(
        f"/api/v1/manufacturing/orders/{order.id}/complete/",
        {"produced_quantity": "100.0000", "wastage_quantity": "0.0000"},
        format="json",
    )
    assert res_denied.status_code == status.HTTP_403_FORBIDDEN

    # Role with Manufacturing.Edit succeeds (200)
    editor_role = Role.objects.create(
        name="Mfg Editor",
        matrix={"Manufacturing": {"View": True, "Create": True, "Edit": True}},
    )
    editor_user = User.objects.create_user(
        email="mfgedit@zamirzac.com",
        name="Mfg Editor",
        password="StrongPassword123!",
        role=editor_role,
    )
    c2 = APIClient()
    c2.force_authenticate(user=editor_user)
    res_ok = c2.post(
        f"/api/v1/manufacturing/orders/{order.id}/complete/",
        {"produced_quantity": "95.0000", "wastage_quantity": "5.0000"},
        format="json",
    )
    assert res_ok.status_code == status.HTTP_200_OK
    assert res_ok.data["status"] == "Completed"
