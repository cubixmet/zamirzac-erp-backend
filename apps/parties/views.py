"""
API views for Customer, Supplier, and Transporter management.
"""

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.exports import (
    TabularExportMixin,
    build_document_pdf_response,
    fmt_inr_pdf,
)
from apps.common.permissions import CanViewFullBankDetails, HasERPModulePermission
from apps.common.utils import safe_int_param
from apps.core.models import AuditLog
from apps.core.non_gst import request_in_non_gst_mode
from apps.parties.models import (
    Customer,
    CustomerGroup,
    Supplier,
    SupplierBankAccount,
    Transporter,
    set_primary_supplier_bank_account,
)
from apps.parties.serializers import (
    CustomerGroupSerializer,
    CustomerSerializer,
    SupplierBankAccountSerializer,
    SupplierSerializer,
    TransporterSerializer,
)


class CustomerViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for managing customers.
    Requires CRM or Sales permissions.
    """

    queryset = Customer.objects.select_related("assigned_owner").all()
    serializer_class = CustomerSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["CRM", "Sales"]
    action_permissions_map = {"statement_pdf": "View"}
    export_title = "Customers"
    export_filename = "customers"
    export_headers = ["Code", "Name", "Type", "City", "State", "Phone", "Email", "GSTIN", "Credit Limit", "Status"]
    export_landscape = True

    def get_export_rows(self, queryset):
        from decimal import Decimal

        return [
            [
                c.code,
                c.name,
                c.customer_type,
                c.city or "",
                c.state or "",
                c.phone or "",
                c.email or "",
                c.gstin or "",
                c.credit_limit or Decimal("0.00"),
                c.status,
            ]
            for c in queryset
        ]

    @action(detail=True, methods=["get"], url_path="statement-pdf")
    def statement_pdf(self, request, pk=None):
        from decimal import Decimal
        from django.utils import timezone
        from apps.core.non_gst import request_in_non_gst_mode
        from apps.sales.models import SalesInvoice

        cust = self.get_object()
        non_gst = request_in_non_gst_mode(request)
        invoices = SalesInvoice.objects.filter(customer=cust, is_non_gst=non_gst).exclude(status="Cancelled").order_by("invoice_date", "id")

        tot_billed = Decimal("0.00")
        tot_received = Decimal("0.00")
        tot_balance = Decimal("0.00")
        rows = []
        for inv in invoices:
            total = inv.total_amount or Decimal("0.00")
            rec = inv.received_amount or Decimal("0.00")
            bal = inv.balance_amount or Decimal("0.00")
            tot_billed += total
            tot_received += rec
            tot_balance += bal
            rows.append([inv.code, str(inv.invoice_date), inv.status, fmt_inr_pdf(total), fmt_inr_pdf(rec), fmt_inr_pdf(bal)])

        party_lines = [cust.name]
        if cust.address or cust.city or cust.state:
            party_lines.append(", ".join(p for p in [cust.address, cust.city, cust.state] if p))
        if cust.gstin:
            party_lines.append(f"GSTIN: {cust.gstin}")
        if cust.phone or cust.email:
            party_lines.append(" · ".join(p for p in [cust.phone, cust.email] if p))

        return build_document_pdf_response(
            doc_title="Customer Statement",
            doc_number=cust.code,
            doc_date=str(timezone.localdate()),
            status_label=cust.status,
            party_heading="Customer",
            party_lines=party_lines,
            meta_pairs=[
                ("Customer Type", cust.customer_type),
                ("Credit Limit", fmt_inr_pdf(cust.credit_limit)),
                ("Invoices Count", str(len(rows))),
            ],
            columns=[("Invoice", 1.8, "left"), ("Date", 1.3, "left"), ("Status", 1.2, "left"), ("Total", 1.5, "right"), ("Received", 1.5, "right"), ("Balance", 1.5, "right")],
            line_rows=rows or [["-", "No active invoices", "-", "-", "-", "-"]],
            totals_rows=[
                ("Total Billed", fmt_inr_pdf(tot_billed), False),
                ("Total Received", fmt_inr_pdf(tot_received), False),
                ("Outstanding Balance", fmt_inr_pdf(tot_balance), True),
            ],
            filename=f"{cust.code}_statement.pdf",
            paper_size=(request.query_params.get("paper") or "A4").upper(),
        )

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            from rest_framework.exceptions import NotFound
            raise NotFound(f"Customer '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        customer_type = self.request.query_params.get("type")
        status_filter = self.request.query_params.get("status")
        q = self.request.query_params.get("q")

        if customer_type and customer_type != "all":
            qs = qs.filter(customer_type=customer_type)
        if status_filter:
            qs = qs.filter(status=status_filter)
        if q:
            qs = qs.filter(name__icontains=q)
        return qs

    def destroy(self, request, *args, **kwargs):
        from django.db.models import ProtectedError
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {
                    "error": {
                        "message": "Cannot delete this customer because historical invoices, orders, or accounting records depend on it. Mark the customer as Inactive instead."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )


def _build_group_metrics_map(group_names, non_gst_mode: bool):
    """
    Bulk-computes customer counts, member summaries, total sales, and outstanding balances
    for a list of CustomerGroup names using two queries (avoiding N+1 lookups).
    """
    from decimal import Decimal
    from django.db.models import Q
    from apps.sales.models import SalesInvoice

    normalized_names = [n.strip().lower() for n in group_names if n and n.strip()]
    metrics = {
        key: {
            "customer_count": 0,
            "total_sales": 0.0,
            "outstanding": 0.0,
            "customers": [],
        }
        for key in normalized_names
    }
    if not normalized_names:
        return metrics

    name_filter = Q()
    for n in group_names:
        if n and n.strip():
            name_filter |= Q(customer_group__iexact=n.strip())

    matched_customers = list(
        Customer.objects.filter(name_filter, is_active=True)
        .order_by("name")
        .values("id", "code", "name", "customer_group")
    )
    if not matched_customers:
        return metrics

    cust_to_group = {}
    for c in matched_customers:
        key = (c["customer_group"] or "").strip().lower()
        if key in metrics:
            cust_to_group[c["id"]] = key
            metrics[key]["customer_count"] += 1
            metrics[key]["customers"].append(
                {"id": c["id"], "code": c["code"], "name": c["name"]}
            )

    if cust_to_group:
        inv_aggs = (
            SalesInvoice.objects.filter(
                customer_id__in=list(cust_to_group.keys()),
                is_non_gst=non_gst_mode,
            )
            .exclude(status="Cancelled")
            .values("customer_id")
            .annotate(
                total_sales=Sum("total_amount"),
                outstanding=Sum("balance_amount"),
            )
        )
        for row in inv_aggs:
            key = cust_to_group.get(row["customer_id"])
            if key in metrics:
                metrics[key]["total_sales"] += float(
                    row["total_sales"] or Decimal("0.00")
                )
                metrics[key]["outstanding"] += float(
                    row["outstanding"] or Decimal("0.00")
                )

    return metrics


class CustomerGroupViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Customer Groups (price lists, payment terms, and group reporting).
    Requires CRM or Sales permissions.
    """

    queryset = CustomerGroup.objects.all()
    serializer_class = CustomerGroupSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["CRM", "Sales"]
    export_title = "Customer Groups"
    export_filename = "customer_groups"
    export_headers = [
        "Group",
        "Customers",
        "Price List",
        "Payment Terms",
        "Total Sales",
        "Outstanding",
    ]

    def get_export_rows(self, queryset):
        non_gst = request_in_non_gst_mode(self.request)
        metrics_map = _build_group_metrics_map(
            [g.name for g in queryset], non_gst_mode=non_gst
        )
        rows = []
        for g in queryset:
            stats = metrics_map.get(g.name.strip().lower(), {})
            rows.append(
                [
                    g.name,
                    stats.get("customer_count", 0),
                    g.price_list or "",
                    g.payment_terms or "",
                    stats.get("total_sales", 0.0),
                    stats.get("outstanding", 0.0),
                ]
            )
        return rows

    def get_queryset(self):
        from django.db.models import Q

        qs = super().get_queryset()
        q = self.request.query_params.get("q")
        terms = self.request.query_params.get("payment_terms")
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(price_list__icontains=q))
        if terms and terms != "all":
            qs = qs.filter(payment_terms=terms)
        return qs

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        if not self.request:
            return ctx
        non_gst = request_in_non_gst_mode(self.request)
        ctx["non_gst_mode"] = non_gst
        if getattr(self, "action", None) == "list":
            group_names = list(self.filter_queryset(self.get_queryset()).values_list("name", flat=True))
            ctx["group_metrics_map"] = _build_group_metrics_map(
                group_names, non_gst_mode=non_gst
            )
        return ctx

    def perform_destroy(self, instance):
        with transaction.atomic():
            Customer.objects.filter(customer_group__iexact=instance.name).update(
                customer_group=""
            )
            instance.delete()


class SupplierViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for managing vendors and suppliers.
    Requires Purchase permissions.
    """

    queryset = Supplier.objects.all()
    serializer_class = SupplierSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Purchase"
    export_title = "Suppliers"
    export_filename = "suppliers"
    export_headers = ["Code", "Name", "Category", "City", "State", "Phone", "Email", "GSTIN", "Terms", "Status"]
    export_landscape = True

    def get_export_rows(self, queryset):
        return [
            [
                s.code,
                s.name,
                s.category or "",
                s.city or "",
                s.state or "",
                s.phone or "",
                s.email or "",
                s.gstin or "",
                s.payment_terms,
                s.status,
            ]
            for s in queryset
        ]

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            from rest_framework.exceptions import NotFound

            raise NotFound(f"Supplier '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        category = self.request.query_params.get("category")
        status_filter = self.request.query_params.get("status")

        if category and category != "all":
            qs = qs.filter(category=category)
        if status_filter:
            qs = qs.filter(status=status_filter)
        return qs

    def destroy(self, request, *args, **kwargs):
        from django.db.models import ProtectedError
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {
                    "error": {
                        "message": "Cannot delete this supplier because historical purchase bills, orders, or accounting records depend on it. Mark the supplier as Inactive instead."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )


class TransporterViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for managing transporters and courier agencies.
    """

    queryset = Transporter.objects.all()
    serializer_class = TransporterSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["Settings", "Sales", "Purchase", "Inventory"]


class SupplierBankAccountViewSet(viewsets.ModelViewSet):
    """
    CRUD and lifecycle ViewSet for Supplier bank accounts.
    Default endpoints return masked account numbers.
    Revealing unmasked data requires explicit permission or break-glass justification.
    """

    queryset = SupplierBankAccount.objects.select_related(
        "supplier", "verified_by", "created_by"
    ).all()
    serializer_class = SupplierBankAccountSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Purchase"
    action_permissions_map = {
        "set_primary": "Edit",
        "verify": "Approve",
        "reject_verification": "Approve",
        "approve_shared_account": "Approve",
    }

    def perform_create(self, serializer):
        with transaction.atomic():
            serializer.save(created_by=self.request.user)

    def perform_update(self, serializer):
        with transaction.atomic():
            serializer.save(updated_by=self.request.user)

    def destroy(self, request, *args, **kwargs):
        """
        Deletes a SupplierBankAccount instance and records an AuditLog entry.
        Both operations execute within a single atomic database transaction.
        If audit log creation fails, the deletion is rolled back fail-closed.
        """
        instance = self.get_object()
        try:
            with transaction.atomic():
                account_id = instance.id
                supplier_code = getattr(instance.supplier, "code", "")
                bank_name = instance.bank_name
                ifsc = instance.ifsc_code
                acc_num = instance.account_number or ""
                mask = f"•••• {acc_num[-4:]}" if len(acc_num) >= 4 else "••••"

                instance.delete()

                AuditLog.objects.create(
                    user=request.user,
                    user_name=getattr(request.user, "name", "System"),
                    action="DeleteBankAccount",
                    module="Purchase",
                    record=f"ACC-{account_id}",
                    ip_address=self._get_client_ip(request),
                    device=request.META.get("HTTP_USER_AGENT", "")[:255],
                    description=(
                        f"Deleted bank account ID {account_id} ({bank_name}, IFSC: {ifsc}, "
                        f"Account: {mask}) for Supplier {supplier_code}."
                    ),
                )
        except Exception:
            return Response(
                {
                    "error": "Failed to delete bank account due to an audit or database error."
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(status=status.HTTP_204_NO_CONTENT)

    def get_queryset(self):
        qs = super().get_queryset()
        supplier_id = self.request.query_params.get("supplier")
        is_primary = self.request.query_params.get("is_primary")
        status_filter = self.request.query_params.get("verification_status")
        q = self.request.query_params.get("q")

        if supplier_id:
            parsed_sup = safe_int_param(supplier_id)
            if parsed_sup is None:
                return qs.none()
            qs = qs.filter(supplier_id=parsed_sup)
        if is_primary is not None:
            if is_primary.lower() in ["true", "1"]:
                qs = qs.filter(is_primary=True)
            elif is_primary.lower() in ["false", "0"]:
                qs = qs.filter(is_primary=False)
        if status_filter:
            qs = qs.filter(verification_status=status_filter)
        if q:
            qs = qs.filter(beneficiary_name__icontains=q)
        return qs

    def _get_client_ip(self, request):
        x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
        if x_forwarded_for:
            return x_forwarded_for.split(",")[0].strip()
        return request.META.get("REMOTE_ADDR")

    @action(
        detail=True,
        methods=["post"],
        url_path="reveal",
        permission_classes=[IsAuthenticated, CanViewFullBankDetails],
    )
    def reveal(self, request, pk=None):
        """
        Reveals the unmasked bank account number.
        Strictly requires CanViewFullBankDetails.
        Synchronously records an audit event BEFORE returning sensitive data.
        Fails closed (HTTP 500) if audit logging fails.
        """
        account = self.get_object()

        # Audit logging prior to returning sensitive payload
        try:
            justification = getattr(request, "_break_glass_justification", None)
            desc = f"Unmasked bank account ID {account.id} for Supplier {account.supplier.code}."
            if justification:
                desc += f" Break-glass justification: {justification}"

            AuditLog.objects.create(
                user=request.user,
                user_name=getattr(request.user, "name", "System"),
                action="RevealSensitiveBankDetails",
                module="Purchase",
                record=f"ACC-{account.id}",
                ip_address=self._get_client_ip(request),
                device=request.META.get("HTTP_USER_AGENT", "")[:255],
                description=desc,
            )
        except Exception:
            # FAIL CLOSED: Never expose sensitive data if security audit fails
            return Response(
                {
                    "error": "Security audit logging failed. Sensitive data cannot be revealed."
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        resp = Response(
            {
                "id": account.id,
                "beneficiary_name": account.beneficiary_name,
                "account_number": account.account_number,
                "ifsc_code": account.ifsc_code,
                "bank_name": account.bank_name,
                "branch_name": account.branch_name,
                "account_type": account.account_type,
                "revealed_at": timezone.now().isoformat(),
            }
        )
        resp["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        resp["Pragma"] = "no-cache"
        return resp

    @action(detail=True, methods=["post"], url_path="set-primary")
    def set_primary(self, request, pk=None):
        """
        Atomically sets this account as primary and demotes existing primaries.
        Requires Edit permission on Purchase module.
        """
        account = self.get_object()
        updated_account = set_primary_supplier_bank_account(
            supplier_id=account.supplier_id,
            target_account_id=account.id,
            user=request.user,
        )
        serializer = self.get_serializer(updated_account)
        return Response(serializer.data)

    @action(detail=True, methods=["post"], url_path="verify")
    def verify(self, request, pk=None):
        """
        Authorized verification endpoint. Prevents clients from self-asserting verification.
        Requires Approve permission. Enforces strict Maker-Checker separation of duties:
        No user, including superusers, may verify their own bank account.
        State transition and audit log are atomic; rolls back if audit fails.
        """
        account = self.get_object()

        # Maker-Checker (Separation of Duties): Creator cannot verify their own account
        if account.created_by_id and account.created_by_id == request.user.id:
            return Response(
                {
                    "error": "Separation of duties violation: The creator of a bank account cannot verify it."
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        method = request.data.get("method")
        valid_methods = ["Manual Cheque", "Bank Statement", "Penny Drop API"]
        if method not in valid_methods:
            return Response(
                {
                    "error": f"Invalid verification method. Allowed methods: {', '.join(valid_methods)}."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                account.verification_status = "Verified"
                account.verification_method = method
                account.verified_at = timezone.now()
                account.verified_by = request.user
                account.rejection_reason = ""
                account.save(
                    update_fields=[
                        "verification_status",
                        "verification_method",
                        "verified_at",
                        "verified_by",
                        "rejection_reason",
                        "updated_at",
                    ]
                )

                AuditLog.objects.create(
                    user=request.user,
                    user_name=getattr(request.user, "name", "System"),
                    action="VerifyBankAccount",
                    module="Purchase",
                    record=f"ACC-{account.id}",
                    description=f"Verified bank account ID {account.id} for Supplier {account.supplier.code} via {method}.",
                )
        except Exception:
            return Response(
                {
                    "error": "Failed to verify bank account due to an audit or database error."
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        serializer = self.get_serializer(account)
        return Response(serializer.data)


class GstinLookupView(APIView):
    """
    Validates and decodes an Indian GSTIN offline (state, CGST+SGST vs IGST/UTGST/Central,
    PAN, taxpayer entity type) and optionally queries a configured GST API provider.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from apps.common.gstin import inspect_gstin
        from apps.core.models import Company

        gstin = (request.query_params.get("gstin") or "").strip().upper()
        remote_param = str(request.query_params.get("remote") or "").strip().lower()
        fetch_remote: bool | str = (
            "auto" if remote_param == "auto" else remote_param in ("1", "true", "yes")
        )
        company = Company.objects.first()
        company_state = (getattr(company, "state_code", None) or "32").strip()
        if not company_state and getattr(company, "gstin", None) and len(company.gstin) >= 2:
            company_state = company.gstin[:2]

        result = inspect_gstin(
            gstin,
            company_state_code=company_state or "32",
            fetch_remote=fetch_remote,
        )
        return Response(result, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="reject-verification")
    def reject_verification(self, request, pk=None):
        """
        Rejects account verification with mandatory reason.
        Requires Approve permission. Enforces strict Maker-Checker separation of duties:
        No user, including superusers, may reject verification of their own bank account.
        State transition and audit log are atomic; rolls back if audit fails.
        """
        account = self.get_object()

        # Maker-Checker: Creator cannot reject verification of their own account
        if account.created_by_id and account.created_by_id == request.user.id:
            return Response(
                {
                    "error": "Separation of duties violation: The creator of a bank account cannot reject its verification."
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        reason = str(request.data.get("rejection_reason", "")).strip()
        if len(reason) < 10:
            return Response(
                {
                    "error": "A detailed rejection reason (minimum 10 characters) is mandatory."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                account.verification_status = "Rejected"
                account.rejection_reason = reason
                account.verified_at = timezone.now()
                account.verified_by = request.user
                account.save(
                    update_fields=[
                        "verification_status",
                        "rejection_reason",
                        "verified_at",
                        "verified_by",
                        "updated_at",
                    ]
                )

                AuditLog.objects.create(
                    user=request.user,
                    user_name=getattr(request.user, "name", "System"),
                    action="RejectBankAccountVerification",
                    module="Purchase",
                    record=f"ACC-{account.id}",
                    description=f"Rejected verification for bank account ID {account.id} (Supplier {account.supplier.code}). Reason: {reason}.",
                )
        except Exception:
            return Response(
                {
                    "error": "Failed to reject bank account verification due to an audit or database error."
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        serializer = self.get_serializer(account)
        return Response(serializer.data)


class GstinLookupView(APIView):
    """
    Validates and decodes an Indian GSTIN offline (state, CGST+SGST vs IGST/UTGST/Central,
    PAN, taxpayer entity type) and optionally queries a configured GST API provider.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from apps.common.gstin import inspect_gstin
        from apps.core.models import Company

        gstin = (request.query_params.get("gstin") or "").strip().upper()
        remote_param = str(request.query_params.get("remote") or "").strip().lower()
        fetch_remote: bool | str = (
            "auto" if remote_param == "auto" else remote_param in ("1", "true", "yes")
        )
        company = Company.objects.first()
        company_state = (getattr(company, "state_code", None) or "32").strip()
        if not company_state and getattr(company, "gstin", None) and len(company.gstin) >= 2:
            company_state = company.gstin[:2]

        result = inspect_gstin(
            gstin,
            company_state_code=company_state or "32",
            fetch_remote=fetch_remote,
        )
        return Response(result, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="approve-shared-account")
    def approve_shared_account(self, request, pk=None):
        """
        Compliance review endpoint approving a cross-supplier shared account.
        Requires Approve permission and mandatory justification notes.
        Enforces dual control: The user who created the account cannot approve the shared account,
        regardless of superuser status.
        State transition and audit log are atomic; rolls back if audit fails.
        """
        account = self.get_object()

        # Maker-Checker (Dual Control): Creator cannot approve their own shared account
        if account.created_by_id and account.created_by_id == request.user.id:
            return Response(
                {
                    "error": "Separation of duties violation: The creator of a bank account cannot approve its shared-account status."
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        notes = str(request.data.get("compliance_notes", "")).strip()
        if len(notes) < 15:
            return Response(
                {
                    "error": "Compliance justification notes (minimum 15 characters) are required to approve a shared bank account."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                account.compliance_notes = notes
                account.duplicate_detected = False
                account.save(
                    update_fields=[
                        "compliance_notes",
                        "duplicate_detected",
                        "updated_at",
                    ]
                )

                AuditLog.objects.create(
                    user=request.user,
                    user_name=getattr(request.user, "name", "System"),
                    action="ApproveSharedBankAccount",
                    module="Purchase",
                    record=f"ACC-{account.id}",
                    description=f"Approved shared bank account ID {account.id} for Supplier {account.supplier.code}. Justification: {notes}.",
                )
        except Exception:
            return Response(
                {
                    "error": "Failed to approve shared bank account due to an audit or database error."
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        serializer = self.get_serializer(account)
        return Response(serializer.data)


class GstinLookupView(APIView):
    """
    Validates and decodes an Indian GSTIN offline (state, CGST+SGST vs IGST/UTGST/Central,
    PAN, taxpayer entity type) and optionally queries a configured GST API provider.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from apps.common.gstin import inspect_gstin
        from apps.core.models import Company

        gstin = (request.query_params.get("gstin") or "").strip().upper()
        remote_param = str(request.query_params.get("remote") or "").strip().lower()
        fetch_remote: bool | str = (
            "auto" if remote_param == "auto" else remote_param in ("1", "true", "yes")
        )
        company = Company.objects.first()
        company_state = (getattr(company, "state_code", None) or "32").strip()
        if not company_state and getattr(company, "gstin", None) and len(company.gstin) >= 2:
            company_state = company.gstin[:2]

        result = inspect_gstin(
            gstin,
            company_state_code=company_state or "32",
            fetch_remote=fetch_remote,
        )
        return Response(result, status=status.HTTP_200_OK)
