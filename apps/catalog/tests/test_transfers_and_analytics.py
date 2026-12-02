import pytest
from decimal import Decimal
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, StockMovement, UnitOfMeasure, WarehouseStock
from apps.core.models import Branch, Role

User = get_user_model()


@pytest.fixture
def auth_client():
    role = Role.objects.create(
        name="Inventory Manager Test",
        matrix={
            "Inventory": {"View": True, "Create": True, "Edit": True, "Delete": True},
        },
    )
    user = User.objects.create_user(
        email="invmanager@zamirzac.com",
        name="Inventory Manager",
        password="TestPassword123!",
        role=role,
    )
    client = APIClient()
    client.force_authenticate(user=user)
    return client


@pytest.fixture
def sample_data():
    branch_kochi, _ = Branch.objects.get_or_create(
        code="KLM",
        defaults={"name": "Kalamassery Central", "city": "Kochi", "state": "Kerala", "branch_type": "HQ"},
    )
    branch_clt, _ = Branch.objects.get_or_create(
        code="CLT",
        defaults={"name": "Kozhikode Depot", "city": "Kozhikode", "state": "Kerala", "branch_type": "DEPOT"},
    )
    category, _ = Category.objects.get_or_create(
        name="Smart Cards",
        defaults={"slug": "smart-cards"},
    )
    uom, _ = UnitOfMeasure.objects.get_or_create(
        code="Nos",
        defaults={"name": "Numbers"},
    )
    item = Item.objects.create(
        code="TEST-CARD-01",
        name="Test RFID Card",
        item_type="Finished Good",
        category=category,
        uom=uom,
        purchase_price=Decimal("15.00"),
        selling_price=Decimal("35.00"),
        min_stock_alert=10,
    )
    # Seed initial stock in Kochi
    from apps.catalog.services import record_stock_movement
    record_stock_movement(
        item=item,
        branch=branch_kochi,
        movement_type="Stock Adjustment",
        direction="IN",
        quantity=Decimal("500.0000"),
        reference_document="INIT-01",
    )
    return {
        "item": item,
        "from_branch": branch_kochi,
        "to_branch": branch_clt,
    }


@pytest.mark.django_db
def test_stock_transfer_api_executes_atomic_movements(auth_client, sample_data):
    item = sample_data["item"]
    from_b = sample_data["from_branch"]
    to_b = sample_data["to_branch"]

    res = auth_client.post(
        "/api/v1/catalog/transfers/",
        {
            "item": item.code,
            "from_branch": from_b.code,
            "to_branch": to_b.code,
            "quantity": 100,
            "notes": "Emergency restock",
        },
    )
    assert res.status_code == status.HTTP_201_CREATED, res.data
    data = res.data
    assert data["item_code"] == item.code
    assert data["status"] == "Completed"

    # Verify source stock balance deducted
    stock_from = WarehouseStock.objects.get(item=item, branch=from_b)
    assert stock_from.quantity == Decimal("400.0000")

    # Verify destination stock balance increased
    stock_to = WarehouseStock.objects.get(item=item, branch=to_b)
    assert stock_to.quantity == Decimal("100.0000")

    # Verify Transfer Out and Transfer In movements recorded
    out_mov = StockMovement.objects.get(movement_type="Transfer Out", item=item, branch=from_b)
    assert out_mov.direction == "OUT"
    assert out_mov.quantity == Decimal("100.0000")

    in_mov = StockMovement.objects.get(movement_type="Transfer In", item=item, branch=to_b)
    assert in_mov.direction == "IN"
    assert in_mov.quantity == Decimal("100.0000")


@pytest.mark.django_db
def test_product_analytics_and_valuation_endpoints(auth_client, sample_data):
    res_analytics = auth_client.get("/api/v1/catalog/analytics/")
    assert res_analytics.status_code == status.HTTP_200_OK
    assert isinstance(res_analytics.data, list)
    assert any(x["code"] == sample_data["item"].code for x in res_analytics.data)

    res_val = auth_client.get("/api/v1/catalog/valuation/")
    assert res_val.status_code == status.HTTP_200_OK
    assert "total_value" in res_val.data
    assert "by_type" in res_val.data
    assert float(res_val.data["total_value"]) > 0


@pytest.mark.django_db
def test_stock_movement_and_transfer_immutability_and_safe_query_params(auth_client, sample_data):
    item = sample_data["item"]
    from_b = sample_data["from_branch"]
    to_b = sample_data["to_branch"]

    mov = StockMovement.objects.filter(item=item).first()
    assert mov is not None

    transfer_res = auth_client.post(
        "/api/v1/catalog/transfers/",
        {
            "item": item.code,
            "from_branch": from_b.code,
            "to_branch": to_b.code,
            "quantity": 10,
            "notes": "Immutable check",
        },
    )
    assert transfer_res.status_code == status.HTTP_201_CREATED
    transfer_id = transfer_res.data["id"]

    # Ledger entries and transfers are append-only (PATCH/PUT/DELETE return 405)
    for url in (
        f"/api/v1/catalog/movements/{mov.id}/",
        f"/api/v1/catalog/transfers/{transfer_id}/",
    ):
        assert auth_client.patch(url, {"quantity": "999.0000"}, format="json").status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        assert auth_client.put(url, {"quantity": "999.0000"}, format="json").status_code == status.HTTP_405_METHOD_NOT_ALLOWED
        assert auth_client.delete(url).status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    # Malformed integer/date query params must never raise 500s
    for url in (
        "/api/v1/catalog/items/?category=not-an-int",
        "/api/v1/catalog/stock/?branch=missing-branch&item=missing-item",
        "/api/v1/catalog/movements/?branch=missing&item=missing&date_from=not-a-date",
        "/api/v1/catalog/movements/?date_to=32-13-2026",
        "/api/v1/catalog/transfers/?item=not-an-int",
    ):
        assert auth_client.get(url).status_code == status.HTTP_200_OK

    mfg_role = Role.objects.create(name="BOM Viewer Test", matrix={"Manufacturing": {"View": True}})
    mfg_user = User.objects.create_user(
        email="bomviewer@zamirzac.com",
        name="BOM Viewer",
        password="TestPassword123!",
        role=mfg_role,
    )
    mfg_client = APIClient()
    mfg_client.force_authenticate(user=mfg_user)
    assert mfg_client.get("/api/v1/catalog/boms/?finished_good=not-an-int").status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_product_analytics_equivalence_no_multiplication_and_bounded_queries(
    auth_client, sample_data, django_assert_num_queries
):
    from datetime import date, datetime, timedelta
    from unittest.mock import patch

    from django.db.models import Sum
    from django.utils import timezone

    from apps.catalog.models import Item, WarehouseStock
    from apps.core.models import Branch
    from apps.manufacturing.models import ProductionOrder
    from apps.parties.models import Customer, Supplier
    from apps.purchases.models import PurchaseBill, PurchaseBillLine
    from apps.sales.models import SalesInvoice, SalesInvoiceLine

    fixed_now = timezone.make_aware(datetime(2027, 1, 15, 12, 0, 0))

    branch_a = sample_data["from_branch"]
    branch_b = sample_data["to_branch"]
    branch_c = Branch.objects.create(code="TVM", name="Trivandrum Depot", city="TVM", state="Kerala")
    category = sample_data["item"].category
    uom = sample_data["item"].uom

    customer = Customer.objects.create(code="CUST-ANA", name="Analytics Customer", state_code="32")
    supplier = Supplier.objects.create(code="SUP-ANA", name="Analytics Supplier", state_code="32")

    # 1. Multi-warehouse Finished Good with every StockMovement type + multiple sales/purchases/production rows
    fg = sample_data["item"]
    WarehouseStock.objects.update_or_create(
        item=fg, branch=branch_b, defaults={"quantity": Decimal("50.0000")}
    )
    WarehouseStock.objects.update_or_create(
        item=fg, branch=branch_c, defaults={"quantity": Decimal("25.0000")}
    )
    for m_idx, (m_type, m_dir, br, days_ago) in enumerate(
        [
            ("Purchase Receipt", "IN", branch_a, 20),
            ("Purchase Return", "OUT", branch_a, 18),
            ("Sales Dispatch", "OUT", branch_b, 15),
            ("Sales Return", "IN", branch_b, 14),
            ("Stock Adjustment", "IN", branch_c, 12),
            ("Transfer In", "IN", branch_c, 10),
            ("Transfer Out", "OUT", branch_a, 8),
            ("Production Issue", "OUT", branch_a, 6),
            ("Production Receipt", "IN", branch_b, 3),
        ],
        start=1,
    ):
        mov = StockMovement.objects.create(
            item=fg,
            branch=br,
            movement_type=m_type,
            direction=m_dir,
            quantity=Decimal(f"{m_idx * 5}.0000"),
            unit_cost=Decimal("15.00"),
            reference_document=f"ANA-REF-{m_idx}",
        )
        StockMovement.objects.filter(pk=mov.pk).update(created_at=fixed_now - timedelta(days=days_ago))

    inv1 = SalesInvoice.objects.create(
        code="INV-ANA-1", customer=customer, branch=branch_a, invoice_date=date(2026, 11, 1), status="Paid"
    )
    inv2 = SalesInvoice.objects.create(
        code="INV-ANA-2", customer=customer, branch=branch_b, invoice_date=date(2026, 11, 10), status="Pending"
    )
    # Two lines on the same invoice (inv1) tests COUNT(DISTINCT invoice_id) == 2 instead of 3
    SalesInvoiceLine.objects.create(
        invoice=inv1, item=fg, quantity=Decimal("4.0000"), unit_price=Decimal("35.00"), taxable_amount=Decimal("140.00"), line_total=Decimal("140.00")
    )
    SalesInvoiceLine.objects.create(
        invoice=inv1, item=fg, quantity=Decimal("6.0000"), unit_price=Decimal("35.00"), taxable_amount=Decimal("210.00"), line_total=Decimal("210.00")
    )
    SalesInvoiceLine.objects.create(
        invoice=inv2, item=fg, quantity=Decimal("5.0000"), unit_price=Decimal("40.00"), taxable_amount=Decimal("200.00"), line_total=Decimal("200.00")
    )

    bill1 = PurchaseBill.objects.create(
        code="BILL-ANA-1", supplier=supplier, branch=branch_a, bill_date=date(2026, 11, 2), stage="Posted"
    )
    bill2 = PurchaseBill.objects.create(
        code="BILL-ANA-2", supplier=supplier, branch=branch_b, bill_date=date(2026, 11, 5), stage="Posted"
    )
    PurchaseBillLine.objects.create(
        bill=bill1, item=fg, quantity=Decimal("10.0000"), unit_price=Decimal("14.00"), taxable_amount=Decimal("140.00"), line_total=Decimal("140.00")
    )
    PurchaseBillLine.objects.create(
        bill=bill2, item=fg, quantity=Decimal("20.0000"), unit_price=Decimal("16.00"), taxable_amount=Decimal("320.00"), line_total=Decimal("320.00")
    )

    ProductionOrder.objects.create(
        code="PRD-ANA-1", batch_number="B-ANA-01", product=fg, branch=branch_a, planned_quantity=Decimal("50.0000"), produced_quantity=Decimal("45.0000"), order_date=date(2026, 11, 3)
    )
    ProductionOrder.objects.create(
        code="PRD-ANA-2", batch_number="B-ANA-02", product=fg, branch=branch_b, planned_quantity=Decimal("30.0000"), produced_quantity=Decimal("25.0000"), order_date=date(2026, 11, 8)
    )

    # 2. Item with NO movements (uses item.created_at for days_idle)
    no_mov_item = Item.objects.create(
        code="ANA-NO-MOV",
        name="Idle Raw Material",
        item_type="Raw Material",
        category=category,
        uom=uom,
        purchase_price=Decimal("20.00"),
        selling_price=Decimal("0.00"),
    )
    Item.objects.filter(pk=no_mov_item.pk).update(created_at=fixed_now - timedelta(days=42))

    # 3. Item with no StockMovement rows, falling back to WarehouseStock.last_movement_at
    ws_idle_item = Item.objects.create(
        code="ANA-WS-IDLE",
        name="Consumable Last Movement",
        item_type="Consumable",
        category=category,
        uom=uom,
        purchase_price=Decimal("5.00"),
        selling_price=Decimal("8.00"),
    )
    WarehouseStock.objects.create(
        item=ws_idle_item,
        branch=branch_a,
        quantity=Decimal("12.0000"),
        last_movement_at=fixed_now - timedelta(days=17),
    )

    # 4. Service item with zero cost and sales fallback
    service_item = Item.objects.create(
        code="ANA-SERVICE",
        name="Installation Service",
        item_type="Service",
        category=category,
        uom=uom,
        purchase_price=Decimal("0.00"),
        selling_price=Decimal("100.00"),
    )
    SalesInvoiceLine.objects.create(
        invoice=inv2, item=service_item, quantity=Decimal("3.0000"), unit_price=Decimal("100.00"), taxable_amount=Decimal("0.00"), line_total=Decimal("0.00")
    )

    # 5. Negative stock item with recent movement
    neg_item = Item.objects.create(
        code="ANA-NEG",
        name="Oversold Stock Item",
        item_type="Raw Material",
        category=category,
        uom=uom,
        purchase_price=Decimal("12.00"),
        selling_price=Decimal("18.00"),
    )
    WarehouseStock.objects.create(item=neg_item, branch=branch_a, quantity=Decimal("-12.5000"))
    neg_mov = StockMovement.objects.create(
        item=neg_item,
        branch=branch_a,
        movement_type="Sales Dispatch",
        direction="OUT",
        quantity=Decimal("12.5000"),
        unit_cost=Decimal("12.00"),
        reference_document="ANA-NEG-1",
    )
    StockMovement.objects.filter(pk=neg_mov.pk).update(created_at=fixed_now - timedelta(days=5))

    # Reference computation mirroring the exact legacy N+1 implementation
    legacy_results = []
    for item in Item.objects.select_related("category", "uom").prefetch_related("warehouse_stocks").all():
        sales_lines = SalesInvoiceLine.objects.filter(item=item)
        sales_qty = float(sales_lines.aggregate(q=Sum("quantity"))["q"] or 0)
        sales_revenue = float(sales_lines.aggregate(r=Sum("taxable_amount"))["r"] or 0)
        sales_freq = sales_lines.values("invoice_id").distinct().count()

        purch_lines = PurchaseBillLine.objects.filter(item=item)
        purch_qty = float(purch_lines.aggregate(q=Sum("quantity"))["q"] or 0)
        purch_cost = float(purch_lines.aggregate(c=Sum("taxable_amount"))["c"] or 0)

        prod_orders = ProductionOrder.objects.filter(product=item)
        production_qty = float(prod_orders.aggregate(p=Sum("produced_quantity"))["p"] or 0)

        current_stock = float(item.warehouse_stocks.aggregate(s=Sum("quantity"))["s"] or 0)
        mov = StockMovement.objects.filter(item=item).order_by("-created_at").first()
        latest_mov = item.warehouse_stocks.filter(last_movement_at__isnull=False).order_by("-last_movement_at").first()
        if mov and mov.created_at:
            days_idle = (fixed_now - mov.created_at).days
        elif latest_mov and latest_mov.last_movement_at:
            days_idle = (fixed_now - latest_mov.last_movement_at).days
        elif item.created_at:
            days_idle = (fixed_now - item.created_at).days
        else:
            days_idle = 0

        unit_purchase = float(item.purchase_price or 0)
        unit_sell = float(item.selling_price or 0)
        cost = purch_cost if purch_cost > 0 else (sales_qty * unit_purchase)
        sell_value = sales_revenue if sales_revenue > 0 else (sales_qty * unit_sell)
        profit = sell_value - (sales_qty * unit_purchase)
        margin = (profit / sell_value * 100) if sell_value > 0 else 0.0

        legacy_results.append({
            "code": item.code,
            "name": item.name,
            "type": item.item_type,
            "category": item.category.name if item.category else "General",
            "unit": item.uom.code if item.uom else "Nos",
            "sales_qty": sales_qty,
            "sales_frequency": sales_freq,
            "purchase_qty": purch_qty,
            "production_qty": production_qty,
            "stock": current_stock,
            "purchase_price": unit_purchase,
            "selling_price": unit_sell,
            "cost": round(cost, 2),
            "sell_value": round(sell_value, 2),
            "profit": round(profit, 2),
            "margin": round(margin, 2),
            "days_idle": days_idle,
        })

    # Constant query count: 6 analytics queries (items, sales, purchases, production, warehouse_stocks, stock_movements)
    with patch("django.utils.timezone.now", return_value=fixed_now):
        with django_assert_num_queries(6):
            res = auth_client.get("/api/v1/catalog/analytics/")

    assert res.status_code == status.HTTP_200_OK
    assert res.data == legacy_results

    by_code = {row["code"]: row for row in res.data}
    assert by_code[fg.code]["sales_qty"] == 15.0
    assert by_code[fg.code]["sales_frequency"] == 2
    assert by_code[fg.code]["purchase_qty"] == 30.0
    assert by_code[fg.code]["production_qty"] == 70.0
    assert by_code[fg.code]["stock"] == 575.0
    assert by_code[fg.code]["days_idle"] == 3
    assert by_code["ANA-NO-MOV"]["days_idle"] == 42
    assert by_code["ANA-WS-IDLE"]["days_idle"] == 17
    assert by_code["ANA-SERVICE"]["cost"] == 0.0
    assert by_code["ANA-NEG"]["stock"] == -12.5
    assert by_code["ANA-NEG"]["days_idle"] == 5
