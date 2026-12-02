"""
API views for Finance application.
Step 1: Core Financial Infrastructure + Audit Remediation.
Step 2: General Ledger Double-Entry Engine.
Provides CRUD operations for FiscalYear, AccountingPeriod, Account, BankAccount, CashAccount, and JournalEntry.
Requires Accounting module permissions via HasERPModulePermission.
"""

import csv
import io
from decimal import Decimal, InvalidOperation
from django.db.models import Exists, OuterRef, Q
from django.http import HttpResponse
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.permissions import HasERPModulePermission
from apps.common.utils import (
    safe_date_param,
    safe_int_param,
    sanitize_csv_cell,
    sanitize_csv_filename,
)
from apps.core.models import AuditLog
from apps.finance.crypto import mask_account_number
from apps.finance.models import (
    Account,
    AccountingPeriod,
    BankAccount,
    CashAccount,
    FiscalYear,
    JournalEntry,
    JournalEntryLine,
    PaymentBatch,
)
from apps.finance.serializers import (
    AccountSerializer,
    AccountingPeriodSerializer,
    BankAccountSerializer,
    CashAccountSerializer,
    FiscalYearSerializer,
    JournalEntrySerializer,
    PaymentBatchSerializer,
)
from apps.finance.services import (
    PaymentLifecycleError,
    allocate_bills_to_batch,
    approve_payment_batch,
    cancel_payment_batch,
    export_payment_batch,
    recall_exported_batch,
    reconcile_payment_batch_responses,
    reject_payment_batch,
    submit_batch_for_approval,
)


class FiscalYearViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for Fiscal Year accounting calendars.
    Supports explicit close and reopen actions gated by Accounting permissions.
    """

    queryset = FiscalYear.objects.all()
    serializer_class = FiscalYearSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Accounting"

    def get_queryset(self):
        qs = super().get_queryset()
        is_closed = self.request.query_params.get("is_closed")
        q = self.request.query_params.get("q")

        if is_closed is not None:
            qs = qs.filter(is_closed=is_closed.lower() in ["true", "1"])
        if q:
            qs = qs.filter(Q(code__icontains=q) | Q(name__icontains=q))
        return qs

    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        """Explicitly closes a fiscal year to prevent further postings."""
        fy = self.get_object()
        if fy.is_closed:
            return Response(
                {"error": {"message": "Fiscal year is already closed."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        fy.is_closed = True
        fy.save(update_fields=["is_closed", "updated_at"])
        AuditLog.objects.create(
            user=request.user,
            user_name=request.user.name,
            action="Close",
            module="Accounting",
            record=fy.code,
            description=f"Closed Fiscal Year {fy.code}.",
        )
        return Response(self.get_serializer(fy).data)

    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        """Reopens a closed fiscal year."""
        fy = self.get_object()
        if not fy.is_closed:
            return Response(
                {"error": {"message": "Fiscal year is already open."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        fy.is_closed = False
        fy.save(update_fields=["is_closed", "updated_at"])
        AuditLog.objects.create(
            user=request.user,
            user_name=request.user.name,
            action="Reopen",
            module="Accounting",
            record=fy.code,
            description=f"Reopened Fiscal Year {fy.code}.",
        )
        return Response(self.get_serializer(fy).data)


class AccountingPeriodViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for Accounting Periods within fiscal years.
    Supports explicit lock and unlock actions.
    """

    queryset = AccountingPeriod.objects.select_related("fiscal_year").all()
    serializer_class = AccountingPeriodSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Accounting"

    def get_queryset(self):
        qs = super().get_queryset()
        fiscal_year_id = self.request.query_params.get("fiscal_year")
        is_locked = self.request.query_params.get("is_locked")
        q = self.request.query_params.get("q")

        if fiscal_year_id:
            parsed_fy = safe_int_param(fiscal_year_id)
            if parsed_fy is None:
                return qs.none()
            qs = qs.filter(fiscal_year_id=parsed_fy)
        if is_locked is not None:
            qs = qs.filter(is_locked=is_locked.lower() in ["true", "1"])
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(fiscal_year__code__icontains=q))
        return qs

    @action(detail=True, methods=["post"])
    def lock(self, request, pk=None):
        """Explicitly locks an accounting period against transaction posting."""
        period = self.get_object()
        if period.is_locked:
            return Response(
                {"error": {"message": "Accounting period is already locked."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        period.is_locked = True
        period.save(update_fields=["is_locked", "updated_at"])
        AuditLog.objects.create(
            user=request.user,
            user_name=request.user.name,
            action="Lock",
            module="Accounting",
            record=period.name,
            description=f"Locked Accounting Period {period.name} ({period.fiscal_year.code}).",
        )
        return Response(self.get_serializer(period).data)

    @action(detail=True, methods=["post"])
    def unlock(self, request, pk=None):
        """Unlocks an accounting period."""
        period = self.get_object()
        if not period.is_locked:
            return Response(
                {"error": {"message": "Accounting period is already unlocked."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if period.fiscal_year.is_closed:
            return Response(
                {
                    "error": {
                        "message": f"Cannot unlock period because parent fiscal year '{period.fiscal_year.code}' is closed."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        period.is_locked = False
        period.save(update_fields=["is_locked", "updated_at"])
        AuditLog.objects.create(
            user=request.user,
            user_name=request.user.name,
            action="Unlock",
            module="Accounting",
            record=period.name,
            description=f"Unlocked Accounting Period {period.name} ({period.fiscal_year.code}).",
        )
        return Response(self.get_serializer(period).data)


class AccountViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for Chart of Accounts (COA) entities.
    Requires Accounting module permissions.
    """

    queryset = Account.objects.select_related("parent").with_balances()
    serializer_class = AccountSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Accounting"

    def get_queryset(self):
        qs = super().get_queryset()
        account_type = self.request.query_params.get("account_type")
        is_group = self.request.query_params.get("is_group")
        is_active = self.request.query_params.get("is_active")
        parent_id = self.request.query_params.get("parent")
        q = self.request.query_params.get("q")

        if account_type:
            qs = qs.filter(account_type=account_type)
        if is_group is not None:
            qs = qs.filter(is_group=is_group.lower() in ["true", "1"])
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() in ["true", "1"])
        if parent_id:
            parsed_parent = safe_int_param(parent_id)
            if parsed_parent is None:
                return qs.none()
            qs = qs.filter(parent_id=parsed_parent)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(name__icontains=q)
                | Q(description__icontains=q)
            )
        return qs


class BankAccountViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for Bank Accounts.
    Requires Accounting module permissions.
    """

    queryset = BankAccount.objects.select_related("gl_account", "branch").all()
    serializer_class = BankAccountSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Accounting"

    def get_queryset(self):
        qs = super().get_queryset()
        branch_id = self.request.query_params.get("branch")
        is_active = self.request.query_params.get("is_active")
        q = self.request.query_params.get("q")

        if branch_id:
            parsed_branch = safe_int_param(branch_id)
            if parsed_branch is None:
                return qs.none()
            qs = qs.filter(branch_id=parsed_branch)
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() in ["true", "1"])
        if q:
            q_clean = q.strip()
            q_filter = (
                Q(name__icontains=q_clean)
                | Q(bank_name__icontains=q_clean)
                | Q(branch_name__icontains=q_clean)
            )
            # Restrict account_number matching strictly to exact last 4 digits so callers
            # cannot enumerate full masked account numbers via substring probing.
            if q_clean.isdigit() and len(q_clean) == 4:
                q_filter |= Q(account_number__iendswith=q_clean)
            qs = qs.filter(q_filter)
        return qs


class CashAccountViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for Cash and Petty Cash Accounts.
    Requires Accounting module permissions.
    """

    queryset = CashAccount.objects.select_related("gl_account", "branch").all()
    serializer_class = CashAccountSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Accounting"

    def get_queryset(self):
        qs = super().get_queryset()
        branch_id = self.request.query_params.get("branch")
        is_active = self.request.query_params.get("is_active")
        q = self.request.query_params.get("q")

        if branch_id:
            parsed_branch = safe_int_param(branch_id)
            if parsed_branch is None:
                return qs.none()
            qs = qs.filter(branch_id=parsed_branch)
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() in ["true", "1"])
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(custodian__icontains=q))
        return qs


class JournalEntryViewSet(viewsets.ModelViewSet):
    """
    CRUD and operational ViewSet for General Ledger Journal Entries.
    Allows editing and deletion of Draft entries.
    Posted entries are strictly immutable and can only be reversed.
    Requires Accounting module permissions.
    """

    queryset = (
        JournalEntry.objects.select_related(
            "fiscal_year",
            "accounting_period",
            "branch",
            "posted_by",
            "reversal_of",
        )
        .prefetch_related("lines__account", "lines__branch")
        .all()
    )
    serializer_class = JournalEntrySerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Accounting"

    def get_queryset(self):
        qs = super().get_queryset()
        status_filter = self.request.query_params.get("status")
        entry_type = self.request.query_params.get("entry_type")
        fy = self.request.query_params.get("fiscal_year")
        period = self.request.query_params.get("accounting_period")
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")
        q = self.request.query_params.get("q")

        if status_filter:
            qs = qs.filter(status=status_filter)
        if entry_type:
            qs = qs.filter(entry_type=entry_type)
        if fy:
            parsed_fy = safe_int_param(fy)
            if parsed_fy is None:
                return qs.none()
            qs = qs.filter(fiscal_year_id=parsed_fy)
        if period:
            parsed_period = safe_int_param(period)
            if parsed_period is None:
                return qs.none()
            qs = qs.filter(accounting_period_id=parsed_period)
        if date_from:
            parsed_from = safe_date_param(date_from)
            if parsed_from is None:
                return qs.none()
            qs = qs.filter(date__gte=parsed_from)
        if date_to:
            parsed_to = safe_date_param(date_to)
            if parsed_to is None:
                return qs.none()
            qs = qs.filter(date__lte=parsed_to)
        if q:
            line_matches = JournalEntryLine.objects.filter(
                journal_entry=OuterRef("pk"),
                description__icontains=q,
            )
            qs = qs.filter(
                Q(entry_number__icontains=q)
                | Q(narration__icontains=q)
                | Exists(line_matches)
            )
        return qs

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.status == "Posted":
            return Response(
                {
                    "error": {
                        "message": "Posted journal entries are immutable and cannot be deleted. Use the reversal action instead."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"])
    def post(self, request, pk=None):
        """
        Posts a Draft journal entry to the General Ledger.
        Validates double-entry balancing and period locking.
        """
        entry = self.get_object()
        if entry.status == "Posted":
            return Response(
                {"error": {"message": "Journal entry is already posted."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            entry.post(user=request.user)
        except Exception as e:
            return Response(
                {"error": {"message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(self.get_serializer(entry).data)

    @action(detail=True, methods=["post"])
    def reverse(self, request, pk=None):
        """
        Reverses a posted journal entry, creating a linked Reversal entry with inverted Dr/Cr lines.
        Accepts optional reversal_date and narration in request payload.
        """
        entry = self.get_object()
        if entry.status != "Posted":
            return Response(
                {"error": {"message": "Only posted journal entries can be reversed."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if entry.is_reversed:
            return Response(
                {
                    "error": {
                        "message": f"Journal entry '{entry.entry_number}' has already been reversed."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        reversal_date = request.data.get("reversal_date")
        narration = request.data.get("narration")

        try:
            rev_entry = entry.reverse(
                user=request.user,
                reversal_date=reversal_date,
                narration=narration,
            )
        except Exception as e:
            return Response(
                {"error": {"message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            self.get_serializer(rev_entry).data,
            status=status.HTTP_201_CREATED,
        )


class PaymentBatchViewSet(viewsets.ModelViewSet):
    """
    CRUD and lifecycle ViewSet for Payment Batches.
    Governs bill allocation, maker-checker approvals, and pre/post-export cancellation.
    Requires Accounting module permissions.
    """

    queryset = (
        PaymentBatch.objects.select_related(
            "company_bank_account", "approved_by", "exported_by", "recalled_by"
        )
        .prefetch_related("items__purchase_bill", "items__supplier")
        .all()
    )
    serializer_class = PaymentBatchSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Accounting"
    action_permissions_map = {
        "allocate_bills": "Edit",
        "submit_for_approval": "Edit",
        "approve": "Approve",
        "reject": "Approve",
        "cancel": "Edit",
        "recall": "Approve",
        "export": "Export",
        "download_file": "Export",
        "reconcile": "Edit",
    }

    def get_queryset(self):
        qs = super().get_queryset()
        status_param = self.request.query_params.get("status")
        q = self.request.query_params.get("q")
        if status_param:
            qs = qs.filter(status=status_param)
        if q:
            qs = qs.filter(
                Q(batch_number__icontains=q) | Q(bank_reference__icontains=q)
            )
        return qs

    def perform_create(self, serializer):
        if not serializer.validated_data.get("batch_number"):
            serializer.validated_data["batch_number"] = (
                PaymentBatch.next_batch_number()
            )
        serializer.save(created_by=self.request.user)

    def perform_destroy(self, instance):
        if instance.status not in ["Draft", "Cancelled"]:
            raise serializers.ValidationError(
                {
                    "error": (
                        f"Cannot delete batch in status '{instance.status}'. "
                        "Only Draft or Cancelled batches can be deleted."
                    )
                }
            )
        if instance.export_count > 0:
            raise serializers.ValidationError(
                {"error": "Cannot delete a batch that has been exported to a bank."}
            )
        instance.delete()

    @action(detail=True, methods=["post"])
    def allocate_bills(self, request, pk=None):
        """Allocates purchase bills to this draft batch with deterministic row-locking."""
        batch = self.get_object()
        bill_ids = request.data.get("bill_ids", [])
        if not bill_ids or not isinstance(bill_ids, list):
            return Response(
                {
                    "error": {
                        "message": "bill_ids must be a non-empty list of integers."
                    }
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            allocate_bills_to_batch(batch, bill_ids, user=request.user)
        except PaymentLifecycleError as e:
            return Response(
                {"error": {"message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        batch.refresh_from_db()
        return Response(self.get_serializer(batch).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def submit_for_approval(self, request, pk=None):
        """Submits a draft batch for management approval."""
        batch = self.get_object()
        try:
            updated = submit_batch_for_approval(batch.id, user=request.user)
        except PaymentLifecycleError as e:
            return Response(
                {"error": {"message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self.get_serializer(updated).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        """Approves a submitted batch with strict maker-checker validation."""
        batch = self.get_object()
        try:
            updated = approve_payment_batch(batch.id, user=request.user)
        except PaymentLifecycleError as e:
            return Response(
                {"error": {"message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self.get_serializer(updated).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        """Rejects a submitted batch with mandatory recorded reason."""
        batch = self.get_object()
        reason = request.data.get("reason", "")
        try:
            updated = reject_payment_batch(
                batch.id, user=request.user, reason=reason
            )
        except PaymentLifecycleError as e:
            return Response(
                {"error": {"message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self.get_serializer(updated).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        """Cancels a pre-export batch, releasing bill reservations."""
        batch = self.get_object()
        reason = request.data.get("reason", "")
        try:
            updated = cancel_payment_batch(
                batch.id, user=request.user, reason=reason
            )
        except PaymentLifecycleError as e:
            return Response(
                {"error": {"message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self.get_serializer(updated).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def recall(self, request, pk=None):
        """Executes a verified post-export bank recall."""
        batch = self.get_object()
        bank_reference = request.data.get("bank_reference", "")
        recall_reason = request.data.get("recall_reason", "")
        try:
            updated = recall_exported_batch(
                batch.id,
                user=request.user,
                bank_reference=bank_reference,
                recall_reason=recall_reason,
            )
        except PaymentLifecycleError as e:
            return Response(
                {"error": {"message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(self.get_serializer(updated).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post", "get"])
    def export(self, request, pk=None):
        """
        Generates bank payment file export.
        - Default JSON: Returns masked account preview for UI review.
        - format='file' or 'csv': Returns unmasked bank execution CSV for portal upload.
        """
        batch = self.get_object()
        try:
            batch_obj, export_items = export_payment_batch(
                batch.id, user=request.user
            )
        except PaymentLifecycleError as e:
            return Response(
                {"error": {"message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        fmt = request.query_params.get("format") or (request.data.get("format") if isinstance(request.data, dict) else None)
        if fmt in ["file", "csv"]:
            return self._build_bank_csv_response(batch_obj, export_items, request.user)

        sanitized_items = [
            {
                **item,
                "account_number": mask_account_number(item.get("account_number", "")),
            }
            for item in export_items
        ]
        response = Response(
            {
                "batch": self.get_serializer(batch_obj).data,
                "items": sanitized_items,
            },
            status=status.HTTP_200_OK,
        )
        response["Cache-Control"] = "no-store, private"
        response["Pragma"] = "no-cache"
        return response

    @action(detail=True, methods=["get", "post"], url_path="download-file")
    def download_file(self, request, pk=None):
        """
        Direct bank gateway execution file download for authorized personnel.
        Returns unmasked account numbers formatted in standard portal CSV.
        """
        batch = self.get_object()
        try:
            batch_obj, export_items = export_payment_batch(
                batch.id, user=request.user
            )
        except PaymentLifecycleError as e:
            return Response(
                {"error": {"message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self._build_bank_csv_response(batch_obj, export_items, request.user)

    def _build_bank_csv_response(self, batch_obj, export_items, user):
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Payment Reference",
            "Beneficiary Name",
            "Account Number",
            "IFSC Code",
            "Amount",
            "Payment Method",
            "Bill Reference",
        ])
        for item in export_items:
            raw_amount = item.get("amount", "")
            amount_cell = ""
            if raw_amount not in (None, ""):
                try:
                    amount_cell = Decimal(str(raw_amount))
                except (InvalidOperation, ValueError):
                    amount_cell = str(raw_amount)
            row = [
                item.get("instruction_reference", ""),
                item.get("beneficiary_name", ""),
                item.get("account_number", ""),  # Unmasked for banking portal execution
                item.get("ifsc_code", ""),
                amount_cell,
                item.get("payment_method", ""),
                item.get("purchase_bill_code", ""),
            ]
            writer.writerow([sanitize_csv_cell(cell) for cell in row])

        AuditLog.objects.create(
            user=user,
            user_name=getattr(user, "name", "System"),
            action="ExportBankFile",
            module="Accounting",
            record=batch_obj.batch_number,
            description=f"Exported bank execution file for batch {batch_obj.batch_number} ({len(export_items)} items)",
        )

        response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
        filename = sanitize_csv_filename(f"bank_payment_batch_{batch_obj.batch_number}.csv")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "no-store, private"
        response["Pragma"] = "no-cache"
        return response

    @action(detail=True, methods=["post"])
    def reconcile(self, request, pk=None):
        """Reconciles bank response records against this exported batch."""
        batch = self.get_object()
        records = request.data if isinstance(request.data, list) else request.data.get("records", [])
        if not records or not isinstance(records, list):
            return Response(
                {"error": {"message": "records must be a non-empty list of response records."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            reconciliation_results = reconcile_payment_batch_responses(
                batch.id, response_records=records, user=request.user
            )
        except PaymentLifecycleError as e:
            return Response(
                {"error": {"message": str(e)}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        batch.refresh_from_db()
        return Response(
            {
                "batch": self.get_serializer(batch).data,
                "reconciliation": reconciliation_results,
            },
            status=status.HTTP_200_OK,
        )


class SystemReconciliationView(APIView):
    """
    Returns an auditable, read-only system financial and sub-ledger reconciliation:
    - Trial Balance Debit vs Credit
    - Inventory Stock vs Net Movement
    - Accounts Receivable vs Debtors ledger
    - Accounts Payable vs Creditors ledger
    - GST Tax ledgers
    Requires Accounting module permission.
    """

    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Accounting"

    def get(self, request):
        from apps.finance.services import get_system_financial_reconciliation
        data = get_system_financial_reconciliation()
        return Response(data, status=status.HTTP_200_OK)


