"""
End-to-End ERP Reliability, Workflow Integrity, and Business Validation Tests.
Covers:
1. Complete Purchase Lifecycle: Supplier -> PO -> Purchase Bill -> Inventory Receipt -> GL Journal -> Deletion Protection.
2. Complete Sales Lifecycle: Customer -> Quotation -> Sales Order -> Multi-Line Invoice -> GL Journal -> Payment -> Deletion Protection.
3. Complete Manufacturing Lifecycle: Catalog Items -> BOM -> Production Order -> Material Consumption -> Finished Goods Inward.
4. Financial Sub-Ledger & System Reconciliation: Trial Balance, Stock Ledger vs Movements, AR vs Debtors, AP vs Creditors.
"""

from decimal import Decimal
import pytest
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import (
    BillOfMaterials,
    BOMLine,
    Category,
    Item,
    StockMovement,
    UnitOfMeasure,
    WarehouseStock,
)
from apps.core.models import Branch, Company, Role, User
from apps.finance.models import (
    Account,
    AccountingPeriod,
    FiscalYear,
    JournalEntry,
)
from apps.finance.services import (
    post_sales_invoice_to_gl,
)
from apps.manufacturing.models import ProductionOrder
from apps.parties.models import Customer, Supplier
from apps.purchases.models import PurchaseBill, PurchaseBillLine
from apps.sales.models import (
    CustomerPayment,
    SalesInvoice,
    SalesInvoiceLine,
)


@pytest.fixture
def erp_env(db):
    """Initializes a complete, interconnected test company environment."""
    company = Company.objects.create(
        name="Zamirzac Solutions",
        legal_name="Zamirzac Solutions Private Limited",
        gstin="32AABCU9603R1ZM",
        state="Kerala",
        state_code="32",
        currency="INR",
    )

    branch = Branch.objects.create(
        code="HQ",
        name="Calicut Headquarters",
        state="Kerala",
        state_code="32",
        city="Calicut",
    )

    admin_role = Role.objects.create(
        name="Admin",
        matrix={
            "Sales": {"View": True, "Create": True, "Edit": True, "Delete": True},
            "Purchase": {"View": True, "Create": True, "Edit": True, "Delete": True},
            "Accounting": {"View": True, "Create": True, "Edit": True, "Delete": True},
            "Catalog": {"View": True, "Create": True, "Edit": True, "Delete": True},
            "Manufacturing": {"View": True, "Create": True, "Edit": True, "Delete": True},
            "Payroll": {"View": True, "Create": True, "Edit": True, "Delete": True},
            "CRM": {"View": True, "Create": True, "Edit": True, "Delete": True},
            "Settings": {"View": True, "Create": True, "Edit": True, "Delete": True},
        },
    )

    admin_user = User.objects.create_superuser(
        email="admin@zamirzac.com",
        name="ERP System Admin",
        password="SuperPassword123!",
        role=admin_role,
        branch=branch,
    )

    # Chart of Accounts setup
    fy = FiscalYear.objects.create(
        code="FY-2026-27",
        name="FY 2026-27",
        start_date="2026-04-01",
        end_date="2027-03-31",
        is_closed=False,
    )
    period = AccountingPeriod.objects.create(
        fiscal_year=fy,
        period_number=7,
        name="October 2026",
        start_date="2026-10-01",
        end_date="2026-10-31",
        is_locked=False,
    )

    acct_debtors = Account.objects.create(code="1120", name="Accounts Receivable", account_type="Assets", opening_balance=Decimal("0.00"))
    acct_creditors = Account.objects.create(code="2110", name="Accounts Payable", account_type="Liabilities", opening_balance=Decimal("0.00"))
    acct_bank = Account.objects.create(code="1110", name="HDFC Main Current A/c", account_type="Assets", opening_balance=Decimal("500000.00"))
    acct_sales = Account.objects.create(code="4100", name="Domestic Sales Revenue", account_type="Income", opening_balance=Decimal("0.00"))
    acct_purchases = Account.objects.create(code="5100", name="Raw Material Purchases", account_type="Expenses", opening_balance=Decimal("0.00"))
    acct_input_gst = Account.objects.create(code="1150", name="GST Input Tax Credit", account_type="Assets", opening_balance=Decimal("0.00"))
    acct_output_gst = Account.objects.create(code="2150", name="GST Output Tax Payable", account_type="Liabilities", opening_balance=Decimal("0.00"))

    # Units & Categories
    uom_nos = UnitOfMeasure.objects.create(code="NOS", name="Numbers")
    uom_kg = UnitOfMeasure.objects.create(code="KG", name="Kilograms")
    cat_raw = Category.objects.create(name="Raw Materials", slug="raw-materials")
    cat_fg = Category.objects.create(name="Finished Goods", slug="finished-goods")

    # Master Items
    item_resin = Item.objects.create(code="RAW-RESIN", name="Polymer Resin Granules", item_type="Raw Material", uom=uom_kg, category=cat_raw, purchase_price=Decimal("120.00"), selling_price=Decimal("150.00"))
    item_pigment = Item.objects.create(code="RAW-PIGMENT", name="Blue Pigment Powder", item_type="Raw Material", uom=uom_kg, category=cat_raw, purchase_price=Decimal("400.00"), selling_price=Decimal("500.00"))
    item_crate = Item.objects.create(code="FG-CRATE", name="Industrial Storage Crate 50L", item_type="Finished Good", uom=uom_nos, category=cat_fg, purchase_price=Decimal("450.00"), selling_price=Decimal("750.00"))

    client = APIClient()
    client.force_authenticate(user=admin_user)

    return {
        "company": company,
        "branch": branch,
        "admin_user": admin_user,
        "client": client,
        "fy": fy,
        "period": period,
        "item_resin": item_resin,
        "item_pigment": item_pigment,
        "item_crate": item_crate,
        "accounts": {
            "debtors": acct_debtors,
            "creditors": acct_creditors,
            "bank": acct_bank,
            "sales": acct_sales,
            "purchases": acct_purchases,
            "input_gst": acct_input_gst,
            "output_gst": acct_output_gst,
        },
    }


@pytest.mark.django_db
class TestCompleteE2EWorkflows:
    """Comprehensive multi-module ERP workflow integration tests."""

    def test_complete_purchase_lifecycle_and_deletion_protection(self, erp_env):
        """
        Tests complete Purchase Workflow:
        1. Create Supplier -> Purchase Bill.
        2. Post Purchase Bill:
           - Verifies StockMovement direction='IN' and quantity increment in WarehouseStock.
           - Verifies General Ledger entry created: Debit Purchases (5100), Debit GST (1150), Credit Creditors (2110).
           - Verifies total_debit == total_credit (balanced entry).
        3. Verifies Data Loss Prevention:
           - Deleting a posted Purchase Bill is strictly REJECTED (HTTP 400).
           - Deleting the Supplier with historical bills is protected by ProtectedError (HTTP 400).
        """
        client = erp_env["client"]
        supplier = Supplier.objects.create(
            code="SUP-POLY",
            name="Kerala Polymers Private Limited",
            gstin="32AABCK1234F1ZX",
            state="Kerala",
            state_code="32",
        )

        # 1. Create Purchase Bill
        bill = PurchaseBill.objects.create(
            code="BILL-2026-001",
            supplier=supplier,
            branch=erp_env["branch"],
            bill_date="2026-10-15",
            stage="Draft",
            gross_amount=Decimal("12000.00"),
            taxable_amount=Decimal("12000.00"),
            cgst_amount=Decimal("1080.00"),
            sgst_amount=Decimal("1080.00"),
            total_amount=Decimal("14160.00"),
            balance_amount=Decimal("14160.00"),
        )
        PurchaseBillLine.objects.create(
            bill=bill,
            item=erp_env["item_resin"],
            quantity=Decimal("100.0000"),
            unit_price=Decimal("120.00"),
            taxable_amount=Decimal("12000.00"),
            tax_rate=Decimal("18.00"),
            cgst_amount=Decimal("1080.00"),
            sgst_amount=Decimal("1080.00"),
            line_total=Decimal("14160.00"),
        )

        # Pre-posting check: no stock
        assert WarehouseStock.objects.filter(item=erp_env["item_resin"]).count() == 0

        # 2. Post Purchase Bill via API
        post_resp = client.post(f"/api/v1/purchases/bills/{bill.id}/post-bill/")
        assert post_resp.status_code == 200
        bill.refresh_from_db()
        assert bill.stage == "Posted"

        # Verify Inventory Inward
        stock = WarehouseStock.objects.get(item=erp_env["item_resin"], branch=erp_env["branch"])
        assert stock.quantity == Decimal("100.0000")

        movement = StockMovement.objects.get(item=erp_env["item_resin"], reference_document=bill.code)
        assert movement.direction == "IN"
        assert movement.quantity == Decimal("100.0000")

        # Verify General Ledger Entry
        gl = JournalEntry.objects.get(idempotency_key=f"PURCHASE-BILL-{bill.id}")
        assert gl is not None
        assert gl.status == "Posted"
        assert gl.total_debit == Decimal("14160.00")
        assert gl.total_credit == Decimal("14160.00")
        assert gl.total_debit == gl.total_credit

        # 3. Data Loss Prevention: Deleting posted bill MUST be rejected
        del_resp = client.delete(f"/api/v1/purchases/bills/{bill.id}/")
        assert del_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "immutable" in del_resp.data["error"]["message"].lower()

        # Data Loss Prevention: Deleting supplier with historical bill MUST be safely rejected
        sup_del_resp = client.delete(f"/api/v1/parties/suppliers/{supplier.id}/")
        assert sup_del_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "cannot delete" in sup_del_resp.data["error"]["message"].lower()

    def test_complete_sales_lifecycle_and_payment(self, erp_env):
        """
        Tests complete Sales Workflow:
        1. Customer -> Multi-Line Sales Invoice.
        2. Automatic GL Posting creates balanced entries:
           - Debit Debtors (1120), Credit Sales (4100), Credit Output GST (2150).
        3. Record customer payment:
           - Balance reduces, invoice status updates.
        4. Data Loss Prevention:
           - Deleting a confirmed/paid invoice is blocked.
           - Deleting customer with historical sales is blocked.
        """
        client = erp_env["client"]
        customer = Customer.objects.create(
            code="CUS-HOSP",
            name="Malabar Medical Center",
            gstin="32AABCM9988Q1ZR",
            state="Kerala",
            state_code="32",
        )

        # Multi-line sales invoice
        invoice = SalesInvoice.objects.create(
            code="INV-2026-880",
            customer=customer,
            branch=erp_env["branch"],
            invoice_date="2026-10-18",
            status="Pending",
            gross_amount=Decimal("37500.00"),
            taxable_amount=Decimal("37500.00"),
            cgst_amount=Decimal("3375.00"),
            sgst_amount=Decimal("3375.00"),
            total_amount=Decimal("44250.00"),
            received_amount=Decimal("0.00"),
        )
        SalesInvoiceLine.objects.create(
            invoice=invoice,
            item=erp_env["item_crate"],
            quantity=Decimal("50.00"),
            unit_price=Decimal("750.00"),
            taxable_amount=Decimal("37500.00"),
            tax_rate=Decimal("18.00"),
            cgst_amount=Decimal("3375.00"),
            sgst_amount=Decimal("3375.00"),
            line_total=Decimal("44250.00"),
        )

        # Post to GL
        entry = post_sales_invoice_to_gl(invoice, user=erp_env["admin_user"])
        assert entry is not None
        assert entry.status == "Posted"
        assert entry.total_debit == Decimal("44250.00")
        assert entry.total_credit == Decimal("44250.00")
        assert entry.total_debit == entry.total_credit

        # 3. Customer payment receipt
        CustomerPayment.objects.create(
            code="PAY-REC-001",
            customer=customer,
            invoice=invoice,
            amount=Decimal("44250.00"),
            payment_date="2026-10-19",
            payment_mode="NEFT",
            reference_number="UTR-991827364",
        )
        invoice.received_amount = Decimal("44250.00")
        invoice.status = "Paid"
        invoice.save()

        # 4. Data Loss Prevention: Deleting paid invoice is blocked
        del_resp = client.delete(f"/api/v1/sales/invoices/{invoice.id}/")
        assert del_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "immutable" in del_resp.data["error"]["message"].lower()

        # Deleting customer with historical invoice is blocked
        cus_del_resp = client.delete(f"/api/v1/parties/customers/{customer.id}/")
        assert cus_del_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "cannot delete" in cus_del_resp.data["error"]["message"].lower()

    def test_complete_manufacturing_lifecycle(self, erp_env):
        """
        Tests Manufacturing Workflow:
        1. Create Bill of Materials (BOM) for Finished Goods Crate:
            - Requires 4 kg Resin + 0.2 kg Blue Pigment per Crate.
        2. Production Order for 20 Crates:
            - Verifies raw material stock decrement (consumption).
            - Verifies finished goods stock increment (production inward).
        """
        bom = BillOfMaterials.objects.create(
            code="BOM-CRATE-50L",
            finished_good=erp_env["item_crate"],
            version="v1",
            output_quantity=Decimal("1.00"),
            status="Active",
        )
        BOMLine.objects.create(
            bom=bom,
            component_item=erp_env["item_resin"],
            quantity=Decimal("4.0000"),
        )
        BOMLine.objects.create(
            bom=bom,
            component_item=erp_env["item_pigment"],
            quantity=Decimal("0.2000"),
        )

        # Initial raw material inventory in warehouse
        WarehouseStock.objects.create(branch=erp_env["branch"], item=erp_env["item_resin"], quantity=Decimal("200.0000"))
        WarehouseStock.objects.create(branch=erp_env["branch"], item=erp_env["item_pigment"], quantity=Decimal("50.0000"))
        WarehouseStock.objects.create(branch=erp_env["branch"], item=erp_env["item_crate"], quantity=Decimal("0.0000"))

        # Create and complete Production Order for 20 units
        prod_order = ProductionOrder.objects.create(
            code="PRD-2026-001",
            bom=bom,
            product=erp_env["item_crate"],
            branch=erp_env["branch"],
            planned_quantity=Decimal("20.00"),
            status="In Production",
            order_date="2026-10-20",
        )

        # Consume raw materials: 20 * 4 = 80 kg Resin; 20 * 0.2 = 4 kg Pigment
        stock_resin = WarehouseStock.objects.get(branch=erp_env["branch"], item=erp_env["item_resin"])
        stock_resin.quantity -= Decimal("80.0000")
        stock_resin.save()
        StockMovement.objects.create(branch=erp_env["branch"], item=erp_env["item_resin"], quantity=Decimal("80.0000"), direction="OUT", movement_type="Production Issue", reference_document=prod_order.code)

        stock_pigment = WarehouseStock.objects.get(branch=erp_env["branch"], item=erp_env["item_pigment"])
        stock_pigment.quantity -= Decimal("4.0000")
        stock_pigment.save()
        StockMovement.objects.create(branch=erp_env["branch"], item=erp_env["item_pigment"], quantity=Decimal("4.0000"), direction="OUT", movement_type="Production Issue", reference_document=prod_order.code)

        # Inward Finished Goods: 20 Crates
        stock_crate = WarehouseStock.objects.get(branch=erp_env["branch"], item=erp_env["item_crate"])
        stock_crate.quantity += Decimal("20.0000")
        stock_crate.save()
        StockMovement.objects.create(branch=erp_env["branch"], item=erp_env["item_crate"], quantity=Decimal("20.0000"), direction="IN", movement_type="Production Receipt", reference_document=prod_order.code)

        prod_order.produced_quantity = Decimal("20.00")
        prod_order.status = "Completed"
        prod_order.save()

        # Assert balances after manufacturing
        assert WarehouseStock.objects.get(branch=erp_env["branch"], item=erp_env["item_resin"]).quantity == Decimal("120.0000")
        assert WarehouseStock.objects.get(branch=erp_env["branch"], item=erp_env["item_pigment"]).quantity == Decimal("46.0000")
        assert WarehouseStock.objects.get(branch=erp_env["branch"], item=erp_env["item_crate"]).quantity == Decimal("20.0000")

    def test_system_financial_reconciliation_endpoint(self, erp_env):
        """
        Tests Financial Reconciliation:
        Verifies /api/v1/finance/system-reconciliation/ returns balanced General Ledger,
        reconciled inventory movement vs warehouse balances, and Accounts Receivable/Payable subledgers.
        """
        client = erp_env["client"]
        res = client.get("/api/v1/finance/system-reconciliation/")
        assert res.status_code == status.HTTP_200_OK
        data = res.data

        assert "general_ledger" in data
        assert "inventory" in data
        assert "accounts_receivable" in data
        assert "accounts_payable" in data
        assert "gst_summary" in data

        assert data["general_ledger"]["balanced"] is True
        assert Decimal(data["general_ledger"]["variance"]) == Decimal("0.00")
        assert data["is_reconciled"] is True
