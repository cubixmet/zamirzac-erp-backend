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
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.http import HttpResponse
from rest_framework import serializers, status, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.exports import (
    TabularExportMixin,
    build_document_pdf_response,
    export_tabular_response,
    fmt_inr_pdf,
)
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


class AccountViewSet(TabularExportMixin, viewsets.ModelViewSet):
    """
    CRUD ViewSet for Chart of Accounts (COA) entities.
    Requires Accounting module permissions.
    """

    queryset = Account.objects.select_related("parent").with_balances()
    serializer_class = AccountSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Accounting"
    export_title = "Chart of Accounts"
    export_filename = "chart_of_accounts"
    export_headers = ["Code", "Account Name", "Type", "Parent", "Is Group", "Current Balance", "Active"]

    def get_export_rows(self, queryset):
        return [
            [
                a.code,
                a.name,
                a.account_type,
                a.parent.name if a.parent else "",
                "Yes" if a.is_group else "No",
                getattr(a, "current_balance", None) if getattr(a, "current_balance", None) is not None else (a.opening_balance or Decimal("0.00")),
                "Active" if a.is_active else "Inactive",
            ]
            for a in queryset
        ]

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


class JournalEntryViewSet(TabularExportMixin, viewsets.ModelViewSet):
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
    action_permissions_map = {"pdf": "View", "reconcile_lines": "Edit"}
    export_title = "Journal Entries"
    export_filename = "journal_entries"
    export_headers = ["Entry No", "Date", "Type", "Narration", "Status", "Total Debit", "Total Credit"]
    export_landscape = True

    def get_export_rows(self, queryset):
        return [
            [
                je.entry_number,
                je.date,
                je.entry_type,
                je.narration or "",
                je.status,
                je.total_debit or Decimal("0.00"),
                je.total_credit or Decimal("0.00"),
            ]
            for je in queryset
        ]

    @action(detail=True, methods=["get"], url_path="pdf")
    def pdf(self, request, pk=None):
        je = self.get_object()
        lines = [
            [
                f"{ln.account.code} — {ln.account.name}" if ln.account else "-",
                ln.description or je.narration or "-",
                fmt_inr_pdf(ln.debit_amount) if (ln.debit_amount or 0) > 0 else "-",
                fmt_inr_pdf(ln.credit_amount) if (ln.credit_amount or 0) > 0 else "-",
            ]
            for ln in je.lines.all()
        ]
        return build_document_pdf_response(
            doc_title="Journal Voucher",
            doc_number=je.entry_number,
            doc_date=str(je.date),
            status_label=je.status,
            party_heading="Posting Context",
            party_lines=[
                f"Entry Type: {je.entry_type}",
                f"Branch: {je.branch.name if je.branch else 'All / HQ'}",
                f"Source: {je.source_document_type or 'Manual'}",
            ],
            meta_pairs=[
                ("Fiscal Year", je.fiscal_year.code if je.fiscal_year else "-"),
                ("Period", je.accounting_period.name if je.accounting_period else "-"),
                ("Posted By", je.posted_by.name if je.posted_by else "-"),
            ],
            columns=[("Account", 3.0, "left"), ("Line Narration", 3.5, "left"), ("Debit", 1.25, "right"), ("Credit", 1.25, "right")],
            line_rows=lines or [["-", "No lines", "-", "-"]],
            totals_rows=[
                ("Total Debit", fmt_inr_pdf(je.total_debit), False),
                ("Total Credit", fmt_inr_pdf(je.total_credit), True),
            ],
            filename=f"{je.entry_number}.pdf",
            notes=je.narration or "",
            paper_size=(request.query_params.get("paper") or "A4").upper(),
        )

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
        # The UI (journal form, cash/bank transfers) sends status="Posted" when the voucher
        # should hit the ledger immediately; status is read-only on the serializer, so post here.
        wants_posted = str(self.request.data.get("status", "")).strip().lower() == "posted"
        with transaction.atomic():
            entry = serializer.save(created_by=self.request.user)
            if wants_posted:
                try:
                    entry.post(user=self.request.user)
                except Exception as exc:
                    raise ValidationError({"status": str(exc)}) from exc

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

    @action(detail=False, methods=["post"], url_path="reconcile-lines")
    def reconcile_lines(self, request):
        """Persist bank reconciliation state on posted journal entry lines."""
        from django.utils import timezone

        raw_ids = request.data.get("line_ids") if isinstance(request.data, dict) else []
        if not isinstance(raw_ids, list) or not raw_ids:
            return Response(
                {"error": {"message": "line_ids must be a non-empty list of journal line IDs."}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        line_ids = []
        for x in raw_ids:
            try:
                line_ids.append(int(x))
            except (TypeError, ValueError):
                return Response({"error": {"message": "Invalid journal line ID."}}, status=status.HTTP_400_BAD_REQUEST)

        reconciled = bool(request.data.get("reconciled", True))
        qs = JournalEntryLine.objects.filter(id__in=line_ids, journal_entry__status="Posted")
        updated = qs.update(is_reconciled=reconciled, reconciled_at=timezone.now() if reconciled else None)
        return Response({"success": True, "updated": updated, "reconciled": reconciled}, status=status.HTTP_200_OK)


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


class GstrExportView(APIView):
    """
    Direct server-side download endpoint for GSTR-1, GSTR-2B (Inward ITC), GSTR-3B, and HSN summary
    in CSV, Excel (.xlsx), or PDF format. Enforces GST Export RBAC and excludes Non-GST invoices.
    """

    permission_classes = [IsAuthenticated]

    def perform_content_negotiation(self, request, force=False):
        renderers = self.get_renderers()
        if renderers:
            return (renderers[0], renderers[0].media_type)
        return super().perform_content_negotiation(request, force=force)

    def _build_export(self, user, report_type: str, fmt: str, year_param, month_param):
        from apps.finance.gstr_service import compile_monthly_gst_data
        from apps.sales.models import SalesInvoiceLine

        if not getattr(user, "is_superuser", False):
            role = getattr(user, "role", None)
            matrix = getattr(role, "matrix", {}) if role else {}
            gst_perms = matrix.get("GST", {}) if isinstance(matrix, dict) else {}
            if not isinstance(gst_perms, dict) or not gst_perms.get("Export", False):
                return Response(
                    {"error": {"code": "PERMISSION_DENIED", "message": "Export permission required for GST."}},
                    status=status.HTTP_403_FORBIDDEN,
                )

        if month_param is not None and not (1 <= month_param <= 12):
            return Response({"error": {"message": "month must be between 1 and 12."}}, status=status.HTTP_400_BAD_REQUEST)

        gst_data = compile_monthly_gst_data(year=year_param, month=month_param)
        period_slug = f"{gst_data['year']}_{gst_data['month']:02d}"
        period_label = gst_data["period_label"]

        if report_type == "gstr1":
            title = f"GSTR-1 Outward Supplies ({period_label})"
            headers = ["Invoice Number", "Customer Name", "Customer GSTIN", "Date", "Taxable", "CGST", "SGST", "IGST", "Total Tax", "Total Amount"]
            rows = [
                [r["code"], r["party"], r["gstin"], r["date"], r["taxable"], r["cgst"], r["sgst"], r["igst"], r["total_tax"], r["total_amount"]]
                for r in gst_data["outward"]["rows"]
            ]
            out = gst_data["outward"]
            totals = ["Total", f"{out['count']} invoices", "", "", out["taxable"], out["cgst"], out["sgst"], out["igst"], out["tax"], ""]
        elif report_type in ("gstr2", "gstr2b"):
            title = f"GSTR-2B Inward Supplies ITC ({period_label})"
            headers = ["Bill Number", "Supplier Inv No", "Supplier Name", "Supplier GSTIN", "Date", "Taxable", "CGST", "SGST", "IGST", "Total Tax", "Total Amount"]
            rows = [
                [r["code"], r["supplier_bill_no"] or "", r["party"], r["gstin"], r["date"], r["taxable"], r["cgst"], r["sgst"], r["igst"], r["total_tax"], r["total_amount"]]
                for r in gst_data["inward"]["rows"]
            ]
            inp = gst_data["inward"]
            totals = ["Total", "", f"{inp['count']} bills", "", "", inp["taxable"], inp["cgst"], inp["sgst"], inp["igst"], inp["tax"], ""]
        elif report_type in ("gstr3b", "summary"):
            title = f"GSTR-3B Tax Summary ({period_label})"
            headers = ["Section", "Description", "Taxable Value", "CGST", "SGST", "IGST", "Total Tax"]
            out = gst_data["outward"]
            inp = gst_data["inward"]
            rows = [
                ["3.1(a)", "Outward Taxable Supplies (Sales)", out["taxable"], out["cgst"], out["sgst"], out["igst"], out["tax"]],
                ["4(A)(5)", "Eligible Input Tax Credit (Purchases)", inp["taxable"], inp["cgst"], inp["sgst"], inp["igst"], inp["tax"]],
                ["5.1", "Net Tax Payable / (Excess ITC)", Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), gst_data["net_tax_payable"]],
            ]
            totals = None
        elif report_type == "hsn":
            title = f"HSN / SAC Outward Summary ({period_label})"
            headers = ["HSN / SAC Code", "Description", "Tax Rate %", "Quantity", "Taxable Value", "CGST", "SGST", "IGST", "Total Amount"]
            lines = SalesInvoiceLine.objects.filter(
                invoice__invoice_date__gte=gst_data["start_date"],
                invoice__invoice_date__lte=gst_data["end_date"],
                invoice__is_non_gst=False,
            ).exclude(invoice__status="Draft").select_related("item")
            grouped: dict[tuple[str, str], dict] = {}
            for ln in lines:
                hsn = (getattr(ln.item, "hsn_code", "") if ln.item else "") or "9989"
                rate_str = f"{ln.tax_rate or Decimal('0.00'):.2f}"
                key = (hsn, rate_str)
                bucket = grouped.setdefault(
                    key,
                    {
                        "desc": getattr(ln.item, "name", "") if ln.item else (ln.description or "Goods/Services"),
                        "qty": Decimal("0.00"),
                        "taxable": Decimal("0.00"),
                        "cgst": Decimal("0.00"),
                        "sgst": Decimal("0.00"),
                        "igst": Decimal("0.00"),
                        "total": Decimal("0.00"),
                    },
                )
                bucket["qty"] += ln.quantity or Decimal("0.00")
                bucket["taxable"] += ln.taxable_amount or Decimal("0.00")
                bucket["cgst"] += ln.cgst_amount or Decimal("0.00")
                bucket["sgst"] += ln.sgst_amount or Decimal("0.00")
                bucket["igst"] += ln.igst_amount or Decimal("0.00")
                bucket["total"] += ln.line_total or Decimal("0.00")
            rows = [
                [hsn, d["desc"], rate_str, d["qty"], d["taxable"], d["cgst"], d["sgst"], d["igst"], d["total"]]
                for (hsn, rate_str), d in sorted(grouped.items())
            ]
            totals = None
        else:
            return Response(
                {"error": {"message": "type must be one of gstr1, gstr2, gstr3b, summary, or hsn."}},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            return export_tabular_response(
                fmt,
                title=title,
                subtitle=f"Period: {gst_data['start_date']} to {gst_data['end_date']}",
                sheet_name=report_type.upper(),
                headers=headers,
                rows=rows,
                filename_stem=f"{report_type.upper()}_{period_slug}",
                totals=totals,
                landscape_mode=len(headers) > 6,
            )
        except ValueError as exc:
            return Response({"error": {"message": str(exc)}}, status=status.HTTP_400_BAD_REQUEST)

    def get(self, request):
        report_type = (request.query_params.get("type") or "gstr1").strip().lower()
        fmt = (request.query_params.get("format") or "csv").strip().lower()
        year_param = safe_int_param(request.query_params.get("year"))
        month_param = safe_int_param(request.query_params.get("month"))
        return self._build_export(request.user, report_type, fmt, year_param, month_param)


class GstrSendEmailView(APIView):
    """
    Real GSTR report email endpoint and history feed.
    - GET: returns recent GST email dispatch audit logs.
    - POST: builds the requested period/type Excel (.xlsx) schedule via export_tabular_response
      and emails it via Django SMTP / dispatch_monthly_gstr_email.
    """

    permission_classes = [IsAuthenticated]

    def _has_gst_perm(self, user, perm_name: str) -> bool:
        if getattr(user, "is_superuser", False):
            return True
        role = getattr(user, "role", None)
        matrix = getattr(role, "matrix", {}) if role else {}
        gst_perms = matrix.get("GST", {}) if isinstance(matrix, dict) else {}
        return isinstance(gst_perms, dict) and bool(gst_perms.get(perm_name, False))

    def get(self, request):
        if not self._has_gst_perm(request.user, "View"):
            return Response(
                {"error": {"code": "PERMISSION_DENIED", "message": "View permission required for GST."}},
                status=status.HTTP_403_FORBIDDEN,
            )
        from apps.core.models import AuditLog

        logs = AuditLog.objects.filter(module="GST", action="GSTR_REPORT_EMAILED").order_by("-timestamp")[:50]
        return Response(
            [
                {
                    "id": f"GX-{log.id}",
                    "record": log.record,
                    "description": log.description,
                    "by": log.user_name or "System",
                    "at": log.timestamp.strftime("%d %b %Y, %H:%M") if log.timestamp else "",
                }
                for log in logs
            ],
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        if not self._has_gst_perm(request.user, "Export"):
            return Response(
                {"error": {"code": "PERMISSION_DENIED", "message": "Export permission required for GST."}},
                status=status.HTTP_403_FORBIDDEN,
            )
        from apps.finance.gstr_service import dispatch_monthly_gstr_email

        data = request.data if isinstance(request.data, dict) else {}
        report_type = str(data.get("type") or data.get("report_type") or "all").strip().lower()
        year_param = safe_int_param(data.get("year"))
        month_param = safe_int_param(data.get("month"))
        if month_param is not None and not (1 <= month_param <= 12):
            return Response({"error": {"message": "month must be between 1 and 12."}}, status=status.HTTP_400_BAD_REQUEST)

        recipients = data.get("recipients")
        custom_subject = str(data.get("subject") or "").strip() or None
        custom_body = str(data.get("body") or "").strip() or None

        attachments = []
        if report_type in ("gstr1", "gstr2", "gstr2b", "gstr3b", "summary", "hsn"):
            export_resp = GstrExportView()._build_export(request.user, report_type, "xlsx", year_param, month_param)
            if export_resp.status_code == 200:
                cd = export_resp.get("Content-Disposition", "")
                fname = f"{report_type.upper()}_report.xlsx"
                if 'filename="' in cd:
                    fname = cd.split('filename="', 1)[1].split('"', 1)[0]
                elif "filename=" in cd:
                    fname = cd.split("filename=", 1)[1].split(";", 1)[0].strip().strip('"')
                attachments.append(
                    (fname, export_resp.content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                )

        res = dispatch_monthly_gstr_email(
            recipient_emails=recipients,
            year=year_param,
            month=month_param,
            request_user=request.user,
            report_type=report_type,
            custom_subject=custom_subject,
            custom_body=custom_body,
            attachments=attachments or None,
        )
        if res.get("success"):
            return Response(res, status=status.HTTP_200_OK)
        return Response(res, status=status.HTTP_400_BAD_REQUEST)



