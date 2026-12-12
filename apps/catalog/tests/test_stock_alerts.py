"""
Unit tests for Inventory Low Stock and Dead Stock automated advisory dispatch.
"""

from decimal import Decimal
import pytest
from django.core import mail
from django.utils import timezone
from apps.core.models import Branch, Role, SystemSetting, User
from apps.catalog.models import Category, Item, UnitOfMeasure, WarehouseStock
from apps.catalog.stock_alert_service import (
    compile_inventory_alerts,
    dispatch_inventory_stock_alerts_email,
)
from apps.catalog.tasks import dispatch_inventory_stock_alerts_task


@pytest.fixture
def stock_alert_test_setup(db):
    branch = Branch.objects.create(code="BR-ALERTS", name="Alerts Warehouse", state_code="32", is_active=True)
    role = Role.objects.create(
        name="Warehouse Lead",
        matrix={"Inventory": {"View": True, "Create": True, "Edit": True, "Delete": True}},
    )
    user = User.objects.create(
        email="warehouse_lead@zamirzac.com",
        name="Warehouse Lead",
        role=role,
        branch=branch,
        is_staff=True,
    )
    cat = Category.objects.create(name="PVC Materials", slug="pvc-materials")
    uom = UnitOfMeasure.objects.create(code="Nos", name="Numbers")

    # 1. Low stock item: min_stock_alert=20, stock=5
    item_low = Item.objects.create(
        code="RM-ALERT-LOW",
        name="Low Ribbon Consumable",
        category=cat,
        uom=uom,
        purchase_price=Decimal("1500.00"),
        min_stock_alert=Decimal("20.00"),
        status="Active",
    )
    WarehouseStock.objects.create(
        item=item_low,
        branch=branch,
        quantity=Decimal("5.0000"),
        last_movement_at=timezone.now(),
    )

    # 2. Dead stock item: positive stock, but last moved 200 days ago (> 180 days / 6 months)
    item_dead = Item.objects.create(
        code="RM-ALERT-DEAD",
        name="Old Stagnant Overlay Sheet",
        category=cat,
        uom=uom,
        purchase_price=Decimal("800.00"),
        min_stock_alert=Decimal("0.00"),
        status="Active",
    )
    WarehouseStock.objects.create(
        item=item_dead,
        branch=branch,
        quantity=Decimal("50.0000"),
        last_movement_at=timezone.now() - timezone.timedelta(days=200),
    )

    # 3. Healthy item: high stock, moved recently
    item_healthy = Item.objects.create(
        code="RM-ALERT-HEALTHY",
        name="Healthy Fast Moving PVC",
        category=cat,
        uom=uom,
        purchase_price=Decimal("500.00"),
        min_stock_alert=Decimal("10.00"),
        status="Active",
    )
    WarehouseStock.objects.create(
        item=item_healthy,
        branch=branch,
        quantity=Decimal("100.0000"),
        last_movement_at=timezone.now() - timezone.timedelta(days=5),
    )

    return {
        "user": user,
        "branch": branch,
        "item_low": item_low,
        "item_dead": item_dead,
        "item_healthy": item_healthy,
    }


@pytest.mark.django_db
def test_compile_inventory_alerts(stock_alert_test_setup):
    """Verifies that low stock and dead stock (> 180 days) are properly categorized."""
    data = compile_inventory_alerts(dead_stock_days=180)

    low_codes = [i["code"] for i in data["low_stock"]]
    assert "RM-ALERT-LOW" in low_codes
    assert "RM-ALERT-HEALTHY" not in low_codes

    dead_codes = [i["code"] for i in data["dead_stock"]]
    assert "RM-ALERT-DEAD" in dead_codes
    assert "RM-ALERT-HEALTHY" not in dead_codes

    # Blocked capital on dead stock: 50 * 800 = 40,000.00
    assert data["total_blocked_value"] >= Decimal("40000.00")


@pytest.mark.django_db
def test_dispatch_inventory_stock_alerts_email(stock_alert_test_setup):
    """Verifies that HTML stock advisory email is dispatched to designated recipients."""
    mail.outbox.clear()
    recipients = ["store@zamirzac.com", "operations@zamirzac.com"]

    res = dispatch_inventory_stock_alerts_email(
        recipient_emails=recipients,
        dead_stock_days=180,
        request_user=stock_alert_test_setup["user"],
    )

    assert res["success"] is True
    assert res["low_stock_count"] >= 1
    assert res["dead_stock_count"] >= 1
    assert len(mail.outbox) == 1

    msg = mail.outbox[0]
    assert "Inventory Alert" in msg.subject
    assert msg.to == recipients
    assert "Low Stock Items" in msg.body or "RM-ALERT-LOW" in msg.body


@pytest.mark.django_db
def test_dispatch_inventory_stock_alerts_task_switch(stock_alert_test_setup):
    """Verifies that Celery task respects send_stock_alert_emails switch in SystemSetting."""
    SystemSetting.objects.update_or_create(
        section="inventory",
        defaults={"data": {"send_stock_alert_emails": False, "dead_stock_days": "180"}},
    )

    res = dispatch_inventory_stock_alerts_task()
    assert res.get("skipped") is True
    assert res.get("reason") == "send_stock_alert_emails is disabled"

    # With force=True, executes and delivers email
    mail.outbox.clear()
    res_force = dispatch_inventory_stock_alerts_task(force=True)
    assert res_force.get("success") is True
    assert len(mail.outbox) >= 1
