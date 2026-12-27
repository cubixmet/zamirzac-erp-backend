"""
Tests for Quotations: calculations, GST splits, sequential coding, atomic conversion, and Quotations RBAC.
"""

from decimal import Decimal
import pytest
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APIClient

from apps.catalog.models import Category, Item, UnitOfMeasure
from apps.core.models import Branch, Role, User
from apps.parties.models import Customer
from apps.sales.models import Quotation, SalesInvoice


@pytest.mark.django_db
class TestQuotations:
    """Test suite for Quotations, conversion to invoice, and Quotations module permissions."""

    @pytest.fixture(autouse=True)
    def setup_fixtures(self):
        self.api_client = APIClient()

        # Roles
        self.quote_manager_role = Role.objects.create(
            name="Quotation Manager",
            matrix={
                "Quotations": {
                    "View": True,
                    "Create": True,
                    "Edit": True,
                    "Delete": True,
                },
                "Sales": {"View": True, "Create": True, "Edit": True, "Delete": True},
            },
        )
        self.quote_user = User.objects.create_user(
            email="quotemanager@zamirzac.com",
            name="Sales Head",
            password="Password123!",
            role=self.quote_manager_role,
        )

        self.viewer_role = Role.objects.create(
            name="Quote Viewer",
            matrix={
                "Quotations": {
                    "View": True,
                    "Create": False,
                    "Edit": False,
                    "Delete": False,
                },
                "Sales": {
                    "View": True,
                    "Create": False,
                    "Edit": False,
                    "Delete": False,
                },
            },
        )
        self.viewer_user = User.objects.create_user(
            email="quoteviewer@zamirzac.com",
            name="Viewer",
            password="Password123!",
            role=self.viewer_role,
        )

        # Branch & Customers
        self.branch_kl = Branch.objects.create(
            code="KL-HQ", name="Calicut Branch", state="Kerala", state_code="32"
        )
        self.cust_intra = Customer.objects.create(
            code="CUS-KL",
            name="Farook College",
            customer_type="College",
            state="Kerala",
            state_code="32",
        )
        self.cust_inter = Customer.objects.create(
            code="CUS-TN",
            name="Chennai ID Solutions",
            customer_type="Distributor",
            state="Tamil Nadu",
            state_code="33",
        )

        # Catalog items
        cat = Category.objects.create(name="ID Cards", slug="id-cards")
        uom_nos = UnitOfMeasure.objects.create(code="Nos", name="Numbers")
        self.item_card = Item.objects.create(
            code="FG-IDC-01",
            name="Student ID Card",
            item_type="Finished Good",
            category=cat,
            uom=uom_nos,
            selling_price=Decimal("50.00"),
            default_tax_rate=Decimal("18.00"),
        )

        self.list_url = reverse("quotation-list")

    def test_quotation_server_side_calculation_math(self):
        """
        Tests server-side Decimal computations:
        quantity: 500, unit_price: 30.00, discount: 5%
        gross: 15000.00
        discount: 750.00
        taxable: 14250.00
        tax (18%): 2565.00
        total: 16815.00
        """
        self.api_client.force_authenticate(user=self.quote_user)
        payload = {
            "customer": self.cust_intra.id,
            "branch": self.branch_kl.id,
            "quotation_date": "2026-10-12",
            "lines": [
                {
                    "item": self.item_card.id,
                    "quantity": "500.0000",
                    "unit_price": "30.00",
                    "discount_percentage": "5.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        assert Decimal(data["gross_amount"]) == Decimal("15000.00")
        assert Decimal(data["discount_amount"]) == Decimal("750.00")
        assert Decimal(data["taxable_amount"]) == Decimal("14250.00")
        assert Decimal(data["tax_amount"]) == Decimal("2565.00")
        assert Decimal(data["total_amount"]) == Decimal("16815.00")

    def test_intra_state_gst_split_cgst_sgst(self):
        """Intra-state sales supply splits tax into 50% CGST and 50% SGST."""
        self.api_client.force_authenticate(user=self.quote_user)
        payload = {
            "customer": self.cust_intra.id,
            "branch": self.branch_kl.id,
            "quotation_date": "2026-10-12",
            "lines": [
                {
                    "item": self.item_card.id,
                    "quantity": "100.0000",
                    "unit_price": "100.00",
                    "discount_percentage": "0.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        assert Decimal(data["tax_amount"]) == Decimal("1800.00")
        assert Decimal(data["cgst_amount"]) == Decimal("900.00")
        assert Decimal(data["sgst_amount"]) == Decimal("900.00")
        assert Decimal(data["igst_amount"]) == Decimal("0.00")

    def test_inter_state_gst_split_igst(self):
        """Inter-state sales supply charges 100% IGST."""
        self.api_client.force_authenticate(user=self.quote_user)
        payload = {
            "customer": self.cust_inter.id,
            "branch": self.branch_kl.id,
            "quotation_date": "2026-10-12",
            "lines": [
                {
                    "item": self.item_card.id,
                    "quantity": "100.0000",
                    "unit_price": "100.00",
                    "discount_percentage": "0.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        response = self.api_client.post(self.list_url, payload, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()

        assert Decimal(data["tax_amount"]) == Decimal("1800.00")
        assert Decimal(data["cgst_amount"]) == Decimal("0.00")
        assert Decimal(data["sgst_amount"]) == Decimal("0.00")
        assert Decimal(data["igst_amount"]) == Decimal("1800.00")

    def test_sequential_code_auto_generation(self):
        """Quotation code auto-generates sequential format QT-0001, QT-0002."""
        self.api_client.force_authenticate(user=self.quote_user)
        p1 = {
            "customer": self.cust_intra.id,
            "quotation_date": "2026-10-12",
            "lines": [
                {
                    "item": self.item_card.id,
                    "quantity": "10.0000",
                    "unit_price": "20.00",
                }
            ],
        }
        r1 = self.api_client.post(self.list_url, p1, format="json")
        assert r1.status_code == status.HTTP_201_CREATED
        assert r1.json()["code"] == "QT-0001"

        r2 = self.api_client.post(self.list_url, p1, format="json")
        assert r2.status_code == status.HTTP_201_CREATED
        assert r2.json()["code"] == "QT-0002"

    def test_duplicate_code_is_rejected(self):
        """Duplicate quotation codes are rejected with HTTP 400."""
        self.api_client.force_authenticate(user=self.quote_user)
        p = {
            "code": "QT-CUSTOM-01",
            "customer": self.cust_intra.id,
            "quotation_date": "2026-10-12",
            "lines": [
                {
                    "item": self.item_card.id,
                    "quantity": "10.0000",
                    "unit_price": "20.00",
                }
            ],
        }
        r1 = self.api_client.post(self.list_url, p, format="json")
        assert r1.status_code == status.HTTP_201_CREATED

        r2 = self.api_client.post(self.list_url, p, format="json")
        assert r2.status_code == status.HTTP_400_BAD_REQUEST

    def test_atomic_quotation_conversion_to_invoice(self):
        """
        Converts an accepted quotation to a sales invoice:
        - Creates SalesInvoice with matching customer and lines
        - Updates quotation status to 'Converted'
        - Records invoice reference in converted_to
        """
        self.api_client.force_authenticate(user=self.quote_user)
        p = {
            "code": "QT-CONVERT-ME",
            "customer": self.cust_intra.id,
            "branch": self.branch_kl.id,
            "quotation_date": "2026-10-12",
            "status": "Accepted",
            "lines": [
                {
                    "item": self.item_card.id,
                    "quantity": "50.0000",
                    "unit_price": "40.00",
                    "tax_rate": "18.00",
                }
            ],
        }
        create_res = self.api_client.post(self.list_url, p, format="json")
        assert create_res.status_code == status.HTTP_201_CREATED
        quote_id = create_res.json()["id"]

        convert_url = reverse("quotation-convert-to-invoice", kwargs={"pk": quote_id})
        convert_res = self.api_client.post(convert_url, format="json")
        assert convert_res.status_code == status.HTTP_201_CREATED
        inv_data = convert_res.json()

        # Check created invoice
        inv_code = inv_data["code"]
        assert inv_code.startswith("INV-") and inv_code.endswith("-0001")
        assert Decimal(inv_data["total_amount"]) == Decimal("2360.00")
        assert SalesInvoice.objects.filter(code=inv_code).exists()

        # Check quotation state
        quote = Quotation.objects.get(id=quote_id)
        assert quote.status == "Converted"
        assert quote.converted_to == inv_code

    def test_double_conversion_rejected(self):
        """Attempting to convert an already converted quotation is rejected."""
        self.api_client.force_authenticate(user=self.quote_user)
        quote = Quotation.objects.create(
            code="QT-ALREADY-DONE",
            customer=self.cust_intra,
            quotation_date="2026-10-12",
            status="Converted",
            converted_to="INV-PREV",
        )
        convert_url = reverse("quotation-convert-to-invoice", kwargs={"pk": quote.pk})
        res = self.api_client.post(convert_url, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        data = res.json()
        assert "has already been converted" in str(data)

    def test_viewer_cannot_create_or_convert_quotation(self):
        """User with only View permission cannot create or convert quotations (403 Forbidden)."""
        quote = Quotation.objects.create(
            code="QT-VIEW-ONLY",
            customer=self.cust_intra,
            quotation_date="2026-10-12",
            status="Accepted",
        )
        self.api_client.force_authenticate(user=self.viewer_user)

        # Cannot create
        r_create = self.api_client.post(
            self.list_url,
            {"customer": self.cust_intra.id, "quotation_date": "2026-10-12"},
            format="json",
        )
        assert r_create.status_code == status.HTTP_403_FORBIDDEN

        # Cannot convert
        convert_url = reverse("quotation-convert-to-invoice", kwargs={"pk": quote.pk})
        r_convert = self.api_client.post(convert_url, format="json")
        assert r_convert.status_code == status.HTTP_403_FORBIDDEN

    def test_quotation_send_email_convert_order_and_templates_crud(self):
        """Tests QuotationTemplate CRUD, send-email endpoint, and convert-order endpoint."""
        from django.core import mail

        self.cust_intra.email = "farook@example.com"
        self.cust_intra.save(update_fields=["email"])
        self.api_client.force_authenticate(user=self.quote_user)

        # Create quotation template
        tpl_res = self.api_client.post(
            "/api/v1/sales/quotation-templates/",
            {
                "name": "Campus ID Bundle",
                "description": "500 ID cards bundle",
                "default_terms": "100% advance",
                "lines": [
                    {
                        "item": self.item_card.id,
                        "quantity": "500.000",
                        "unit_price": "25.00",
                        "tax_rate": "18.00",
                    }
                ],
            },
            format="json",
        )
        assert tpl_res.status_code == status.HTTP_201_CREATED
        assert tpl_res.json()["code"].startswith("QTP-")

        # Create quotation and send email
        q_res = self.api_client.post(
            self.list_url,
            {
                "customer": self.cust_intra.id,
                "branch": self.branch_kl.id,
                "quotation_date": "2026-10-15",
                "valid_till": "2026-10-30",
                "status": "Draft",
                "lines": [{"item": self.item_card.id, "quantity": "10.0000", "unit_price": "100.00", "tax_rate": "18.00"}],
            },
            format="json",
        )
        assert q_res.status_code == status.HTTP_201_CREATED
        q_id = q_res.json()["id"]

        mail.outbox.clear()
        mail_res = self.api_client.post(f"/api/v1/sales/quotations/{q_id}/send-email/", {}, format="json")
        assert mail_res.status_code == status.HTTP_200_OK
        assert mail_res.json()["success"] is True
        assert len(mail.outbox) == 1

        # Convert to Sales Order
        so_res = self.api_client.post(f"/api/v1/sales/quotations/{q_id}/convert-order/", {}, format="json")
        assert so_res.status_code == status.HTTP_201_CREATED
        assert so_res.json()["code"].startswith("SO-")
        quote = Quotation.objects.get(id=q_id)
        assert quote.status == "Converted"
        assert quote.converted_to == so_res.json()["code"]
