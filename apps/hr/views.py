"""
API views for Human Resources, Payroll, Attendance, Leaves, and Travel.
Conforms strictly to frontend contracts in src/data/hr.ts and ERP RBAC matrix.
"""

from decimal import Decimal
import calendar
import csv
import datetime as dt
import io
from django.db import connection, transaction
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from typing import Any, cast
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

import hashlib
import re
import secrets
import string
from apps.common.exports import TabularExportMixin, build_document_pdf_response, fmt_inr_pdf
from apps.common.permissions import HasERPModulePermission
from apps.common.utils import haversine_distance_meters
from apps.core.models import Branch, Role, SystemSetting, User, UserManager
from apps.hr.services.email_notifications import (
    claim_welcome_email_slot,
    release_welcome_email_slot,
    send_employee_welcome_email,
    send_payroll_slip_email,
)
from apps.hr.models import (
    AttendanceAppeal,
    AttendanceRecord,
    Department,
    Designation,
    Employee,
    ExpenseClaim,
    Holiday,
    LeaveRequest,
    LeaveType,
    PayrollRun,
    PayrollSlip,
    SalaryRevision,
    TravelClaim,
)
from apps.hr.serializers import (
    AttendanceAppealSerializer,
    AttendancePunchSerializer,
    AttendanceRecordSerializer,
    DepartmentSerializer,
    DesignationSerializer,
    EmployeeSerializer,
    ExpenseClaimSerializer,
    HolidaySerializer,
    LeaveRequestSerializer,
    LeaveTypeSerializer,
    PayrollRunSerializer,
    PayrollSlipSerializer,
    SalaryRevisionSerializer,
    TravelClaimSerializer,
    compute_role_salary_split,
    get_hr_policy_data,
    validate_and_decode_selfie,
)


def is_hr_admin_user(user: Any, extra_roles: list[str] | None = None) -> bool:
    """Check if the user has administrative/HR management access."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return True
    role_name = getattr(getattr(user, "role", None), "name", "")
    allowed_roles = ["Administrator", "HR & Admin", "HR Manager", "HR & Payroll Officer", "Payroll Manager"]
    if extra_roles:
        allowed_roles = allowed_roles + extra_roles
    return role_name in allowed_roles


def get_user_employee(user: Any) -> Employee | None:
    """Find active Employee model matching user email or name."""
    if not user or not getattr(user, "is_authenticated", False):
        return None
    email = getattr(user, "email", None)
    if email:
        emp = Employee.objects.filter(email__iexact=email, is_active=True).first()
        if emp:
            return emp
    name = getattr(user, "name", None)
    if name:
        return Employee.objects.filter(name__iexact=name, is_active=True).first()
    return None


def _is_same_employee(user: Any, employee: Employee | None) -> bool:
    """Return True if the authenticated user owns/matches the target Employee record."""
    if not user or not employee:
        return False
    user_emp = get_user_employee(user)
    if user_emp and user_emp.pk == employee.pk:
        return True
    u_email = str(getattr(user, "email", "") or "").strip().lower()
    e_email = str(getattr(employee, "email", "") or "").strip().lower()
    if u_email and e_email and u_email == e_email:
        return True
    u_name = str(getattr(user, "name", "") or "").strip().lower()
    e_name = str(getattr(employee, "name", "") or "").strip().lower()
    return bool(u_name and e_name and u_name == e_name)


def _is_mobile_user_agent(request: Request) -> bool:
    """Detect whether the HTTP request originates from a real mobile phone/tablet rather than a desktop/laptop OS."""
    platform_hint = str(request.META.get("HTTP_SEC_CH_UA_PLATFORM", "") or "").strip().strip('"').lower()
    mobile_hint = str(request.META.get("HTTP_SEC_CH_UA_MOBILE", "") or "").strip()
    if platform_hint in {"windows", "macos", "mac os x", "chrome os", "chromium os"}:
        return False
    if platform_hint == "linux" and mobile_hint == "?0":
        return False
    ua = str(request.META.get("HTTP_USER_AGENT", "") or "")
    if not re.search(r"android|iphone|ipad|ipod|mobile|blackberry|iemobile|opera mini", ua, re.I):
        return False
    if mobile_hint == "?0" and not re.search(r"android|iphone|ipad|ipod", ua, re.I):
        return False
    return True


def _parse_hhmm_minutes(time_str: str | None) -> int | None:
    """Convert 'HH:MM' string into minutes since midnight."""
    if not time_str or ":" not in str(time_str):
        return None
    try:
        parts = str(time_str).strip().split(":")[:2]
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except Exception:
        pass
    return None


def _apply_auto_checkout_if_due(records, policy: dict, now_dt=None) -> None:
    """
    Close open shifts automatically once default shift_end (e.g. 17:30) has passed.
    Runs lazily on attendance list/today/punch & payroll runs so Celery is not required.
    """
    if not policy.get("auto_checkout_enabled", True):
        return
    if now_dt is None:
        now_dt = timezone.localtime()
    today_date = now_dt.date()
    now_mins = now_dt.hour * 60 + now_dt.minute
    policy_end = str(policy.get("default_shift_end") or "17:30").strip()

    for rec in records:
        if not rec or not rec.check_in or rec.check_in in ("", "—"):
            continue
        if rec.check_out and rec.check_out not in ("", "—"):
            continue
        shift_end_str = policy_end or (getattr(rec.employee, "shift_end", "") or "17:30").strip()
        end_mins = _parse_hhmm_minutes(shift_end_str)
        in_mins = _parse_hhmm_minutes(rec.check_in)
        if end_mins is None or in_mins is None:
            continue
        is_due = (rec.date < today_date) or (rec.date == today_date and now_mins >= end_mins)
        if not is_due:
            continue
        # Only clamp to shift_end if employee checked in at or before shift_end
        close_mins = end_mins if end_mins >= in_mins else in_mins
        close_str = f"{close_mins // 60:02d}:{close_mins % 60:02d}"
        rec.check_out = close_str
        rec.auto_clocked_out = True
        rec.hours_worked = round(Decimal(max(0, close_mins - in_mins)) / Decimal("60.00"), 2)
        rec.save(update_fields=["check_out", "auto_clocked_out", "hours_worked", "updated_at"])


def _acquire_payroll_month_lock(code: str) -> None:
    """Acquire a transaction-scoped PostgreSQL advisory lock for uncreated payroll runs."""
    if connection.vendor == "postgresql":
        lock_key = int.from_bytes(
            hashlib.sha256(f"payroll_generate:{code}".encode("utf-8")).digest()[:8],
            "big",
            signed=True,
        )
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_key])


def _filter_by_safe_date(qs, date_val: Any):
    """Safely filter a queryset on `date` using parse_date, returning empty queryset on invalid dates."""
    if not date_val:
        return qs
    parsed_date = parse_date(str(date_val).strip())
    if not parsed_date:
        return qs.none()
    return qs.filter(date=parsed_date)


def _parse_payroll_year_month(month_str: str | None) -> tuple[int, int]:
    """Parse human-readable month strings like 'December 2026' or '2026-12' into (year, month)."""
    month_names = {
        "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
        "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
        "august": 8, "aug": 8, "september": 9, "sep": 9, "october": 10, "oct": 10,
        "november": 11, "nov": 11, "december": 12, "dec": 12,
    }
    now = timezone.now()
    year = now.year
    month_num = now.month
    if not month_str:
        return year, month_num
    text = str(month_str).strip().lower()
    if "-" in text and len(text.split("-")) >= 2:
        bits = text.split("-")
        if bits[0].isdigit() and len(bits[0]) == 4 and bits[1].isdigit():
            y, m = int(bits[0]), int(bits[1])
            if 1 <= m <= 12:
                return y, m
    for p in text.split():
        if p.isdigit() and len(p) == 4:
            year = int(p)
        elif p in month_names:
            month_num = month_names[p]
    return year, month_num


def _sync_draft_slip_additions(employee: Employee, ref_date: dt.date) -> None:
    """Recompute travel allowance & expense reimbursement on a matching Draft PayrollSlip."""
    year, month_num = ref_date.year, ref_date.month
    month_end = dt.date(year, month_num, calendar.monthrange(year, month_num)[1])
    abbr = ref_date.strftime("%b %Y")
    full = ref_date.strftime("%B %Y")
    slip = (
        PayrollSlip.objects.select_for_update()
        .select_related("payroll_run")
        .filter(
            employee=employee,
            payroll_run__status="Draft",
        )
        .filter(Q(month__icontains=abbr) | Q(month__icontains=full) | Q(payroll_run__code=f"PR-{year}-{month_num:02d}"))
        .first()
    )
    if not slip:
        return

    total_ta = TravelClaim.objects.filter(
        employee=employee,
        claim_date__year=year,
        claim_date__month=month_num,
        status__in=["Approved", "Paid"],
    ).aggregate(total=Sum("allowance"))["total"] or Decimal("0.00")

    total_reimb = ExpenseClaim.objects.filter(
        Q(employee=employee, status="Approved", settlement_mode="Salary Payroll", payroll_run__isnull=True, expense_date__lte=month_end)
        | Q(employee=employee, payroll_run=slip.payroll_run, status__in=["Approved", "Paid"], settlement_mode="Salary Payroll")
    ).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")

    slip.ta = total_ta
    slip.reimbursement = total_reimb
    slip.gross = (
        (slip.basic or Decimal("0.00"))
        + (slip.role_allowance or Decimal("0.00"))
        + (slip.hra or Decimal("0.00"))
        + (slip.conveyance or Decimal("0.00"))
        + (slip.special or Decimal("0.00"))
        + (slip.overtime or Decimal("0.00"))
        + slip.ta
        + slip.reimbursement
        + (slip.adjust or Decimal("0.00"))
    )
    slip.net = max(Decimal("0.00"), slip.gross - (slip.deductions or Decimal("0.00")))
    slip.save(update_fields=["ta", "reimbursement", "gross", "net", "updated_at"])

    if slip.payroll_run_id:
        agg = PayrollSlip.objects.filter(payroll_run_id=slip.payroll_run_id).aggregate(
            g=Sum("gross"),
            d=Sum("deductions"),
            n=Sum("net"),
        )
        PayrollRun.objects.filter(pk=slip.payroll_run_id).update(
            gross_amount=agg["g"] or Decimal("0.00"),
            deductions_amount=agg["d"] or Decimal("0.00"),
            net_amount=agg["n"] or Decimal("0.00"),
        )


class HRModelViewSet(viewsets.ModelViewSet):
    """Base ViewSet providing explicit Request typing for DRF viewsets."""

    request: Request


class DepartmentViewSet(HRModelViewSet):
    """CRUD ViewSet for company departments."""

    queryset = Department.objects.all()
    serializer_class = DepartmentSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Employees"


class DesignationViewSet(HRModelViewSet):
    """CRUD ViewSet for employee designations."""

    queryset = Designation.objects.select_related("department").all()
    serializer_class = DesignationSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Employees"


class EmployeeViewSet(TabularExportMixin, HRModelViewSet):
    """CRUD ViewSet for employee records with dual PK/code lookup."""

    queryset = Employee.objects.select_related("department", "designation").all()
    serializer_class = EmployeeSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Employees"
    export_title = "Employees"
    export_filename = "employees"
    export_headers = ["Code", "Name", "Department", "Designation", "Email", "Phone", "Joined Date", "Gross Salary", "Status"]
    export_landscape = True

    def get_permissions(self):
        # Allow Payroll users to view employee salary rows, export salary structures,
        # and update salary structure components without granting full Employees HR mutation.
        if getattr(self, "action", None) in ("list", "retrieve", "export", "salary_structure"):
            self.erp_modules = ["Employees", "Payroll"]
        else:
            self.erp_modules = ["Employees"]
        return super().get_permissions()

    action_permissions_map = {
        "salary_structure": "Edit",
    }

    def get_export_rows(self, queryset):
        return [
            [
                e.code,
                e.name,
                e.department.name if e.department else "",
                e.designation.title if e.designation else "",
                e.email or "",
                e.phone or "",
                e.joined_date,
                e.gross_salary or Decimal("0.00"),
                e.status,
            ]
            for e in queryset
        ]

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            raise NotFound(f"Employee '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        status_val = self.request.query_params.get("status")
        dept = self.request.query_params.get("department")
        search = self.request.query_params.get("search")
        if status_val:
            qs = qs.filter(status=status_val)
        if dept:
            qs = qs.filter(department__name__iexact=dept)
        if search:
            qs = qs.filter(name__icontains=search)
        return qs

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = (serializer.validated_data.get("email") or "").strip().lower()
        if not email or "@" not in email:
            return Response(
                {"detail": "Valid email address is required to register an employee and send login credentials."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not claim_welcome_email_slot(email):
            return Response(
                {"detail": "Welcome email was already sent recently. Please wait 60 seconds before retrying."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        employee = serializer.save()

        # Provision user credentials
        alphabet = string.ascii_letters + string.digits
        raw_password = "".join(secrets.choice(alphabet) for _ in range(10)) + "#Z1"
        user = User.objects.filter(email__iexact=email).first()
        if not user:
            default_role = Role.objects.filter(name="General Staff").first() or Role.objects.filter(name__icontains="Staff").first() or Role.objects.first()
            user = cast(UserManager, User.objects).create_user(
                email=email,
                password=raw_password,
                name=employee.name,
                role=default_role,
            )
        else:
            user.set_password(raw_password)
            user.save(update_fields=["password"])

        # Dispatch welcome email with credentials
        email_result = send_employee_welcome_email(
            employee=employee,
            raw_password=raw_password,
            request_user=request.user if hasattr(request, "user") else None,
        )

        if not email_result.get("success"):
            release_welcome_email_slot(email)
            err_msg = email_result.get("error") or "Welcome credentials email delivery failed via SMTP."
            transaction.set_rollback(True)
            return Response(
                {"detail": f"Email delivery failed: {err_msg}. Employee was not created."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def perform_create(self, serializer):
        if not _can_approve_expenses(self.request.user):
            user_emp = get_user_employee(self.request.user)
            if user_emp:
                serializer.save(employee=user_emp)
                return
        serializer.save()

    def perform_update(self, serializer):
        old_gross = Decimal(str(serializer.instance.gross_salary or "0.00"))
        old_components = (
            Decimal(str(serializer.instance.basic_salary or "0.00")),
            Decimal(str(serializer.instance.hra or "0.00")),
            Decimal(str(serializer.instance.conveyance or "0.00")),
            Decimal(str(serializer.instance.special_allowance or "0.00")),
            bool(serializer.instance.pf_applicable),
            bool(serializer.instance.esi_applicable),
        )
        employee = serializer.save()
        new_gross = Decimal(str(employee.gross_salary or "0.00"))
        new_components = (
            Decimal(str(employee.basic_salary or "0.00")),
            Decimal(str(employee.hra or "0.00")),
            Decimal(str(employee.conveyance or "0.00")),
            Decimal(str(employee.special_allowance or "0.00")),
            bool(employee.pf_applicable),
            bool(employee.esi_applicable),
        )
        if new_gross != old_gross or new_components != old_components:
            req_user = getattr(getattr(self, "request", None), "user", None)
            approver = (
                getattr(req_user, "name", None)
                or getattr(req_user, "email", None)
                or "HR Admin"
            )
            change_type = (
                "Increment"
                if new_gross > old_gross
                else "Adjustment"
            )
            reason = "Updated from employee salary profile"
            req_data = getattr(getattr(self, "request", None), "data", None)
            if isinstance(req_data, dict) and req_data.get("revision_reason"):
                reason = str(req_data["revision_reason"]).strip()[:255]
            SalaryRevision.objects.create(
                employee=employee,
                effective_date=timezone.localdate(),
                change_type=change_type,
                previous_gross=old_gross,
                new_gross=new_gross,
                reason=reason,
                approved_by=approver,
            )
        email = (employee.email or "").strip().lower()
        if email:
            user = User.objects.filter(email__iexact=email).first()
            if user and not getattr(user, "is_superuser", False):
                if employee.status == "Resigned" and user.is_active:
                    user.is_active = False
                    user.save(update_fields=["is_active"])
                elif employee.status == "Active" and not user.is_active:
                    user.is_active = True
                    user.save(update_fields=["is_active"])

    @action(detail=True, methods=["patch"], url_path="salary-structure")
    def salary_structure(self, request, pk=None):
        """
        Dedicated Payroll endpoint for updating an employee's earnings breakup
        and statutory PF/ESI flags with non-negative validation and SalaryRevision tracking.
        """
        from decimal import InvalidOperation

        employee = self.get_object()
        payload = request.data if isinstance(request.data, dict) else {}

        def _parse_non_neg(key, fallback):
            raw = payload.get(key, fallback)
            try:
                val = Decimal(str(raw if raw not in (None, "") else 0))
            except (InvalidOperation, ValueError, TypeError):
                raise ValidationError({key: f"Enter a valid numeric amount for {key}."})
            if val < Decimal("0.00"):
                raise ValidationError({key: f"{key} cannot be negative."})
            return val.quantize(Decimal("0.01"))

        basic = _parse_non_neg("basic_salary", employee.basic_salary)
        role_alw = _parse_non_neg("role_allowance", employee.role_allowance)
        hra = _parse_non_neg("hra", employee.hra)
        conveyance = _parse_non_neg("conveyance", employee.conveyance)
        special = _parse_non_neg("special_allowance", employee.special_allowance)
        if payload.get("ctc_auto_split") and payload.get("gross_salary") is not None:
            from apps.hr.serializers import compute_ctc_salary_split

            target_gross = _parse_non_neg("gross_salary", employee.gross_salary)
            split = compute_ctc_salary_split(target_gross, role_allowance=role_alw)
            basic = split["basic_salary"]
            hra = split["hra"]
            conveyance = split["conveyance"]
            special = split["special_allowance"]
        elif payload.get("auto_split") and payload.get("gross_salary") is not None:
            target_gross = _parse_non_neg("gross_salary", employee.gross_salary)
            other = hra + conveyance + special
            base_pool = max(Decimal("0.00"), target_gross - other)
            basic, role_alw, _ = compute_role_salary_split(base_pool, designation=employee.designation)
        gross = (basic + role_alw + hra + conveyance + special).quantize(Decimal("0.01"))

        def _parse_bool(key, fallback):
            if key not in payload:
                return fallback
            raw = payload.get(key)
            if isinstance(raw, bool):
                return raw
            return str(raw).strip().lower() in ("true", "1", "yes")

        pf_app = _parse_bool("pf_applicable", employee.pf_applicable)
        esi_app = _parse_bool("esi_applicable", employee.esi_applicable)
        reason = str(payload.get("revision_reason") or payload.get("reason") or "Updated from salary structure").strip()[:255]

        with transaction.atomic():
            locked = Employee.objects.select_for_update().get(pk=employee.pk)
            old_gross = Decimal(str(locked.gross_salary or "0.00"))
            changed = (
                basic != locked.basic_salary
                or role_alw != locked.role_allowance
                or hra != locked.hra
                or conveyance != locked.conveyance
                or special != locked.special_allowance
                or pf_app != locked.pf_applicable
                or esi_app != locked.esi_applicable
            )
            locked.basic_salary = basic
            locked.role_allowance = role_alw
            locked.hra = hra
            locked.conveyance = conveyance
            locked.special_allowance = special
            locked.gross_salary = gross
            locked.pf_applicable = pf_app
            locked.esi_applicable = esi_app
            locked.save(
                update_fields=[
                    "basic_salary",
                    "role_allowance",
                    "hra",
                    "conveyance",
                    "special_allowance",
                    "gross_salary",
                    "pf_applicable",
                    "esi_applicable",
                    "updated_at",
                ]
            )
            if changed:
                approver = getattr(request.user, "name", None) or getattr(request.user, "email", None) or "HR Admin"
                change_type = "Increment" if gross > old_gross else "Adjustment"
                SalaryRevision.objects.create(
                    employee=locked,
                    effective_date=timezone.localdate(),
                    change_type=change_type,
                    previous_gross=old_gross,
                    new_gross=gross,
                    reason=reason,
                    approved_by=approver,
                )

        return Response(self.get_serializer(locked).data, status=status.HTTP_200_OK)

    def perform_destroy(self, instance):
        email = (instance.email or "").strip().lower()
        instance.delete()
        if email:
            User.objects.filter(email__iexact=email, is_superuser=False).delete()

    @action(detail=True, methods=["post"], url_path="resend-welcome")
    def resend_welcome(self, request, pk=None):
        employee = self.get_object()
        email = (employee.email or "").strip().lower()
        if not email or "@" not in email:
            return Response(
                {"success": False, "error": "Employee does not have a valid email configured."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not claim_welcome_email_slot(email):
            return Response(
                {
                    "success": False,
                    "error": "Welcome email was already sent recently. Please wait 60 seconds before resending.",
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        alphabet = string.ascii_letters + string.digits
        raw_password = "".join(secrets.choice(alphabet) for _ in range(10)) + "#Z1"
        user = User.objects.filter(email__iexact=email).first()
        if not user:
            default_role = Role.objects.filter(name__icontains="Staff").first() or Role.objects.first()
            user = cast(UserManager, User.objects).create_user(
                email=email,
                password=raw_password,
                name=employee.name,
                role=default_role,
            )
        else:
            user.set_password(raw_password)
            user.save(update_fields=["password"])

        res = send_employee_welcome_email(
            employee=employee,
            raw_password=raw_password,
            request_user=request.user,
        )
        if not res or not res.get("success"):
            release_welcome_email_slot(email)
            return Response(
                {
                    "success": False,
                    "error": (res or {}).get("error") or "Failed to send welcome email.",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        safe_details = {k: v for k, v in (res or {}).items() if k != "password"}
        return Response(
            {
                "success": True,
                "message": f"Welcome credentials email sent to {email}.",
                "recipient": email,
                "details": safe_details,
            },
            status=status.HTTP_200_OK,
        )


class AttendanceRecordViewSet(TabularExportMixin, HRModelViewSet):
    """CRUD ViewSet for daily attendance check-ins."""

    queryset = AttendanceRecord.objects.select_related("employee").all()
    serializer_class = AttendanceRecordSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Attendance"
    action_permissions_map = {
        "punch": "Create",
        "today": "View",
    }
    export_title = "Attendance Records"
    export_filename = "attendance_records"
    export_headers = ["Date", "Employee Code", "Employee Name", "Status", "Check In", "Check Out", "Hours", "Location"]
    export_landscape = True

    def get_export_rows(self, queryset):
        return [
            [
                a.date,
                a.employee.code if a.employee else "",
                a.employee.name if a.employee else "",
                a.status,
                a.check_in or "",
                a.check_out or "",
                a.hours_worked or Decimal("0.00"),
                a.location or "",
            ]
            for a in queryset
        ]

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        date = self.request.query_params.get("date")
        emp = self.request.query_params.get("employee")
        my_only = self.request.query_params.get("my") in ["true", "1", True]

        is_hr_manager = is_hr_admin_user(user)

        if my_only or not is_hr_manager:
            user_emp = get_user_employee(user)
            if user_emp:
                qs = qs.filter(employee=user_emp)
            elif not is_hr_manager:
                qs = qs.none()

        qs = _filter_by_safe_date(qs, date)
        if emp and is_hr_manager:
            if str(emp).isdigit():
                qs = qs.filter(employee_id=emp)
            else:
                qs = qs.filter(employee__code__iexact=emp)
        return qs

    def list(self, request, *args, **kwargs):
        policy = get_hr_policy_data()
        if policy.get("auto_checkout_enabled", True):
            open_recs = list(
                self.filter_queryset(self.get_queryset())
                .filter(Q(check_out="") | Q(check_out="—"))
                .select_related("employee")[:200]
            )
            if open_recs:
                _apply_auto_checkout_if_due(open_recs, policy)
        return super().list(request, *args, **kwargs)

    @action(detail=False, methods=["get"], url_path="today")
    def today(self, request):
        """
        Returns today's attendance status, active branch geofence, policy, and overtime state
        for the currently authenticated user.
        """
        user = request.user
        employee = None
        if hasattr(user, "email") and user.email:
            employee = Employee.objects.filter(email__iexact=user.email, is_active=True).first()
        if not employee and hasattr(user, "name") and user.name:
            employee = Employee.objects.filter(name__iexact=user.name, is_active=True).first()
        if not employee and (user.is_staff or user.is_superuser):
            employee = Employee.objects.filter(is_active=True).first()

        branch = (
            getattr(employee, "branch", None)
            or getattr(user, "branch", None)
            or Branch.objects.filter(is_active=True).first()
        )

        policy = get_hr_policy_data()
        now_dt = timezone.localtime()
        today_date = now_dt.date()
        record = None
        if employee:
            record = AttendanceRecord.objects.select_related("employee").filter(employee=employee, date=today_date).first()
            if record:
                _apply_auto_checkout_if_due([record], policy, now_dt=now_dt)

        ot_grace = int(policy.get("overtime_grace_minutes") or 60)
        ot_enabled = bool(policy.get("overtime_enabled", True))
        ot_eligible = False
        ot_state = "none"  # none | eligible | active | completed | expired
        if record and record.check_out and record.check_out not in ("", "—"):
            if record.ot_check_out and record.ot_check_out not in ("", "—"):
                ot_state = "completed"
            elif record.ot_check_in and record.ot_check_in not in ("", "—"):
                ot_state = "active"
                ot_eligible = True
            elif ot_enabled:
                ref_mins = _parse_hhmm_minutes(record.check_out)
                now_mins = now_dt.hour * 60 + now_dt.minute
                if ref_mins is not None and 0 <= (now_mins - ref_mins) <= ot_grace:
                    ot_eligible = True
                    ot_state = "eligible"
                else:
                    ot_state = "expired"

        return Response(
            {
                "success": True,
                "has_punched": record is not None,
                "record": AttendanceRecordSerializer(record).data if record else None,
                "employee": EmployeeSerializer(employee).data if employee else None,
                "branch": {
                    "id": branch.pk,
                    "name": branch.name,
                    "latitude": float(branch.latitude) if branch.latitude is not None else 11.2588,
                    "longitude": float(branch.longitude) if branch.longitude is not None else 75.7804,
                    "radius": branch.geofence_radius_meters or 150,
                }
                if branch
                else None,
                "policy": {
                    "auto_checkout_enabled": bool(policy.get("auto_checkout_enabled", True)),
                    "default_shift_end": str(policy.get("default_shift_end") or "17:30"),
                    "overtime_enabled": ot_enabled,
                    "overtime_grace_minutes": ot_grace,
                    "clockin_mobile_only": bool(policy.get("clockin_mobile_only", False)),
                },
                "is_mobile_device": _is_mobile_user_agent(request),
                "ot_eligible": ot_eligible,
                "ot_state": ot_state,
                "server_time": now_dt.strftime("%H:%M:%S"),
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["post"], url_path="punch")
    def punch(self, request):
        """
        Records daily mobile/web employee attendance punch & overtime punch validated against
        device policy and branch physical geofence.
        """
        serializer = AttendancePunchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = cast(dict[str, Any], serializer.validated_data)

        policy = get_hr_policy_data()
        if policy.get("clockin_mobile_only", False) and not _is_mobile_user_agent(request):
            return Response(
                {
                    "success": False,
                    "error": {
                        "code": "MOBILE_DEVICE_REQUIRED",
                        "message": "Attendance clock-in is restricted to mobile phones only by company policy. Open on your mobile phone inside the office.",
                    },
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        user = request.user
        employee_id = data.get("employee_id")

        # 1. Determine employee
        if employee_id and is_hr_admin_user(user):
            employee = Employee.objects.filter(pk=employee_id, is_active=True).first()
        else:
            employee = get_user_employee(user)
            if not employee and is_hr_admin_user(user):
                employee = Employee.objects.filter(is_active=True).first()

        if not employee:
            return Response(
                {
                    "success": False,
                    "error": {
                        "code": "EMPLOYEE_NOT_FOUND",
                        "message": "No active employee profile linked to current user account.",
                    },
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 2. Determine target branch
        branch_id = data.get("branch_id")
        branch = None
        if branch_id:
            branch = Branch.objects.filter(pk=branch_id, is_active=True).first()
        if not branch:
            emp_branch = getattr(employee, "branch", None)
            if emp_branch:
                branch = emp_branch
        if not branch:
            user_branch = getattr(user, "branch", None)
            if user_branch:
                branch = user_branch
        if not branch:
            branch = Branch.objects.filter(is_active=True).first()

        if not branch:
            return Response(
                {
                    "success": False,
                    "error": {
                        "code": "BRANCH_NOT_FOUND",
                        "message": "No active branch found for geofence validation.",
                    },
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 3. Geofence Distance Calculation
        dist = None
        if branch.latitude is not None and branch.longitude is not None:
            dist = haversine_distance_meters(
                data["latitude"],
                data["longitude"],
                branch.latitude,
                branch.longitude,
            )
            max_allowed = branch.geofence_radius_meters or 150
            if dist > max_allowed:
                return Response(
                    {
                        "success": False,
                        "error": {
                            "code": "GEOFENCE_VIOLATION",
                            "message": f"Outside branch geofence boundary. You are {int(dist)}m away from '{branch.name}' (limit: {max_allowed}m).",
                            "distance_meters": round(dist, 1),
                            "allowed_radius_meters": max_allowed,
                            "branch_name": branch.name,
                        },
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # 4. Atomic record creation or checkout
        today = timezone.localdate()
        now_dt = timezone.localtime()
        now_time_str = now_dt.strftime("%H:%M")

        selfie_raw = data.get("selfie")
        selfie_file = None
        if selfie_raw:
            selfie_file = validate_and_decode_selfie(
                selfie_raw,
                filename_prefix=f"selfie_{employee.code}_{today}_{now_time_str.replace(':', '')}",
            )

        grace_mins = int(policy.get("late_grace_minutes") or 5)
        punch_action = data.get("action") or "auto"

        with transaction.atomic():
            record = (
                AttendanceRecord.objects.select_for_update()
                .filter(employee=employee, date=today)
                .first()
            )
            if record:
                _apply_auto_checkout_if_due([record], policy, now_dt=now_dt)

            if not record:
                if punch_action in ("ot_in", "ot_out"):
                    return Response(
                        {
                            "success": False,
                            "error": {
                                "code": "NO_SHIFT_CHECKIN",
                                "message": "Please clock in for your regular shift before starting Overtime.",
                            },
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                # Check-in: compute late_minutes against Employee.shift_start + configured grace
                shift_start_str = (employee.shift_start or "09:30").strip()
                late_mins = 0
                try:
                    sh_h, sh_m = [int(p) for p in shift_start_str.split(":")[:2]]
                    nw_h, nw_m = [int(p) for p in now_time_str.split(":")[:2]]
                    diff = (nw_h * 60 + nw_m) - (sh_h * 60 + sh_m)
                    if diff > grace_mins:
                        late_mins = diff
                except Exception:
                    late_mins = 0
                status_val = "Late" if late_mins > 0 else "Present"
                loc_label = f"{branch.name} (Verified GPS)" if dist is not None else branch.name
                record = AttendanceRecord.objects.create(
                    employee=employee,
                    date=today,
                    status=status_val,
                    check_in=now_time_str,
                    check_out="—",
                    late_minutes=late_mins,
                    location=loc_label,
                    latitude=data.get("latitude"),
                    longitude=data.get("longitude"),
                    accuracy_meters=data.get("accuracy"),
                )
                if selfie_file:
                    record.selfie.save(selfie_file.name or f"selfie_{record.pk}.jpg", selfie_file, save=True)
                action_taken = "Check-in"
            elif not record.check_out or record.check_out in ("", "—"):
                if punch_action in ("ot_in", "ot_out"):
                    return Response(
                        {
                            "success": False,
                            "error": {
                                "code": "SHIFT_NOT_CLOSED",
                                "message": "Your normal shift has not clocked out yet. Clock out first before starting Overtime.",
                            },
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                record.check_out = now_time_str
                record.latitude = data.get("latitude")
                record.longitude = data.get("longitude")
                if data.get("accuracy"):
                    record.accuracy_meters = data.get("accuracy")
                if record.check_in and record.check_in != "—":
                    try:
                        cin_parts = [int(p) for p in record.check_in.split(":")]
                        cout_parts = [int(p) for p in now_time_str.split(":")]
                        cin_mins = cin_parts[0] * 60 + cin_parts[1]
                        cout_mins = cout_parts[0] * 60 + cout_parts[1]
                        elapsed_mins = max(0, cout_mins - cin_mins)
                        record.hours_worked = round(Decimal(elapsed_mins) / Decimal("60.00"), 2)
                    except Exception:
                        pass
                record.location = f"{branch.name} (Verified GPS)" if dist is not None else branch.name
                update_cols = ["check_out", "hours_worked", "location", "latitude", "longitude", "accuracy_meters", "updated_at"]
                if selfie_file:
                    record.check_out_selfie.save(selfie_file.name or f"checkout_{record.pk}.jpg", selfie_file, save=False)
                    update_cols.append("check_out_selfie")
                record.save(update_fields=update_cols)
                action_taken = "Check-out"
            elif punch_action == "ot_in":
                if not policy.get("overtime_enabled", True):
                    return Response(
                        {"success": False, "error": {"code": "OT_DISABLED", "message": "Overtime clock-in is disabled in HR policy."}},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if record.ot_check_in and record.ot_check_in not in ("", "—"):
                    return Response(
                        {"success": False, "error": {"code": "OT_ALREADY_STARTED", "message": f"Overtime already started today at {record.ot_check_in}."}},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                ot_grace = int(policy.get("overtime_grace_minutes") or 60)
                ref_mins = _parse_hhmm_minutes(record.check_out)
                now_mins = now_dt.hour * 60 + now_dt.minute
                if ref_mins is None or (now_mins - ref_mins) < 0 or (now_mins - ref_mins) > ot_grace:
                    return Response(
                        {
                            "success": False,
                            "error": {
                                "code": "OT_GRACE_EXPIRED",
                                "message": f"Overtime clock-in window ({ot_grace} min after {record.check_out}) has expired.",
                            },
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                record.ot_check_in = now_time_str
                record.latitude = data.get("latitude")
                record.longitude = data.get("longitude")
                if data.get("accuracy"):
                    record.accuracy_meters = data.get("accuracy")
                record.location = f"{branch.name} (Verified OT GPS)" if dist is not None else branch.name
                record.save(update_fields=["ot_check_in", "latitude", "longitude", "accuracy_meters", "location", "updated_at"])
                action_taken = "OT Check-in"
            elif punch_action == "ot_out":
                if not record.ot_check_in or record.ot_check_in in ("", "—"):
                    return Response(
                        {"success": False, "error": {"code": "OT_NOT_STARTED", "message": "You have not started Overtime today."}},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if record.ot_check_out and record.ot_check_out not in ("", "—"):
                    return Response(
                        {"success": False, "error": {"code": "OT_ALREADY_ENDED", "message": f"Overtime already ended today at {record.ot_check_out}."}},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                ot_in_mins = _parse_hhmm_minutes(record.ot_check_in) or 0
                now_mins = now_dt.hour * 60 + now_dt.minute
                ot_elapsed = max(0, now_mins - ot_in_mins)
                record.ot_check_out = now_time_str
                record.ot_hours = round(Decimal(ot_elapsed) / Decimal("60.00"), 2)
                record.save(update_fields=["ot_check_out", "ot_hours", "updated_at"])
                action_taken = "OT Check-out"
            else:
                # Default duplicate check-out guard (preserves existing security behavior)
                return Response(
                    {
                        "success": False,
                        "error": {
                            "code": "ALREADY_CLOCKED_OUT",
                            "message": f"You already clocked out today at {record.check_out}.",
                        },
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        return Response(
            {
                "success": True,
                "action": action_taken,
                "message": f"{action_taken} recorded successfully at {now_time_str}.",
                "record": AttendanceRecordSerializer(record, context={"request": request}).data,
                "distance_meters": round(dist, 1) if dist is not None else 0,
            },
            status=status.HTTP_200_OK,
        )


class AttendanceAppealViewSet(HRModelViewSet):
    """CRUD ViewSet for employee attendance appeals with approval actions."""

    queryset = AttendanceAppeal.objects.select_related("employee", "branch").all()
    serializer_class = AttendanceAppealSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Attendance"
    action_permissions_map = {
        "approve": "Edit",
        "reject": "Edit",
    }

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            raise NotFound(f"Attendance appeal '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        can_manage_appeals = is_hr_admin_user(user, extra_roles=["Production & Inventory Supervisor"])
        my_only = self.request.query_params.get("my") in ["true", "1", True]
        if my_only or not can_manage_appeals:
            user_emp = get_user_employee(user)
            if user_emp:
                qs = qs.filter(employee=user_emp)
            elif not can_manage_appeals:
                qs = qs.none()

        status_val = self.request.query_params.get("status")
        emp = self.request.query_params.get("employee")
        date = self.request.query_params.get("date")
        if status_val and status_val.lower() != "all":
            qs = qs.filter(status__iexact=status_val)
        if emp and can_manage_appeals:
            if str(emp).isdigit():
                qs = qs.filter(employee_id=emp)
            else:
                qs = qs.filter(employee__code__iexact=emp)
        qs = _filter_by_safe_date(qs, date)
        return qs

    def perform_create(self, serializer):
        user = self.request.user
        employee = get_user_employee(user)

        target_emp = serializer.validated_data.get("employee") or employee
        if not target_emp:
            raise ValidationError({"detail": "No active employee profile is linked to your user account."})

        count = AttendanceAppeal.objects.count() + 1
        code = f"APL-{count + 100}"
        while AttendanceAppeal.objects.filter(code=code).exists():
            count += 1
            code = f"APL-{count + 100}"

        selfie_file = None
        if not serializer.validated_data.get("selfie"):
            req_data = cast(dict[str, Any], getattr(self.request, "data", {}))
            selfie_raw = req_data.get("selfie")
            if selfie_raw:
                selfie_file = validate_and_decode_selfie(selfie_raw, filename_prefix=f"appeal_{code}")

        instance = serializer.save(
            code=code,
            employee=target_emp,
            date=serializer.validated_data.get("date") or timezone.localdate(),
            time=serializer.validated_data.get("time") or timezone.localtime().strftime("%H:%M"),
        )
        if selfie_file:
            instance.selfie.save(selfie_file.name, selfie_file, save=True)

    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        instance = self.get_object()
        user = request.user
        emp_match = (
            (hasattr(user, "email") and user.email and instance.employee.email.lower() == user.email.lower())
            or (hasattr(user, "name") and user.name and instance.employee.name.lower() == user.name.lower())
        )
        if emp_match and not (user.is_superuser or (user.role and user.role.name == "Administrator")):
            return Response(
                {"detail": "Self-approval is prohibited. Attendance appeals must be approved by another manager or administrator."},
                status=status.HTTP_403_FORBIDDEN,
            )

        reviewer_name = getattr(request.user, "name", "") or request.user.email
        note = request.data.get("note", "")

        with transaction.atomic():
            instance.status = "Approved"
            instance.reviewer = reviewer_name
            instance.review_note = note
            instance.save(update_fields=["status", "reviewer", "review_note", "updated_at"])

            record, created = AttendanceRecord.objects.get_or_create(
                employee=instance.employee,
                date=instance.date,
                defaults={
                    "status": "Present",
                    "check_in": instance.time or "09:00",
                    "location": instance.place or "Client visit",
                },
            )
            if not created and instance.punch_type == "Check-out":
                record.check_out = instance.time or "18:00"
                record.save(update_fields=["check_out", "updated_at"])
            elif not created and instance.punch_type == "Check-in":
                record.status = "Present"
                record.check_in = instance.time or "09:00"
                record.save(update_fields=["status", "check_in", "updated_at"])

        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="reject")
    def reject(self, request, pk=None):
        instance = self.get_object()
        reviewer_name = getattr(request.user, "name", "") or request.user.email
        note = request.data.get("note", "")
        instance.status = "Rejected"
        instance.reviewer = reviewer_name
        instance.review_note = note
        instance.save(update_fields=["status", "reviewer", "review_note", "updated_at"])
        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)


class LeaveTypeViewSet(HRModelViewSet):
    """CRUD ViewSet for leave entitlements and carry-forward rules."""

    queryset = LeaveType.objects.filter(is_active=True)
    serializer_class = LeaveTypeSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Attendance"

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            raise NotFound(f"Leave type '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj


class LeaveRequestViewSet(HRModelViewSet):
    """CRUD ViewSet for employee leave applications with approval actions."""

    queryset = LeaveRequest.objects.select_related("employee").all()
    serializer_class = LeaveRequestSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Attendance"
    action_permissions_map = {
        "approve": "Edit",
        "reject": "Edit",
        "complete": "Edit",
    }

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            raise NotFound(f"Leave request '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        status_val = self.request.query_params.get("status")
        emp = self.request.query_params.get("employee")
        my_only = self.request.query_params.get("my") in ["true", "1", True]

        is_hr_manager = is_hr_admin_user(user)

        if my_only or not is_hr_manager:
            user_emp = get_user_employee(user)
            if user_emp:
                qs = qs.filter(employee=user_emp)
            elif not is_hr_manager:
                qs = qs.none()

        if status_val:
            qs = qs.filter(status=status_val)
        if emp and is_hr_manager:
            if str(emp).isdigit():
                qs = qs.filter(employee_id=emp)
            else:
                qs = qs.filter(employee__code__iexact=emp)
        return qs

    def perform_create(self, serializer):
        user = self.request.user
        target_emp = serializer.validated_data.get("employee")

        if not target_emp:
            target_emp = get_user_employee(user)
            if not target_emp and is_hr_admin_user(user):
                target_emp = Employee.objects.filter(is_active=True).first()

        if not target_emp:
            user_id = getattr(user, "pk", 0) or getattr(user, "id", 0)
            base_code = f"EMP-{user_id:02d}"
            target_emp = Employee.objects.create(
                code=base_code,
                name=getattr(user, "name", "") or str(getattr(user, "email", "Employee")).split("@")[0],
                email=getattr(user, "email", ""),
                status="Active",
            )

        serializer.save(employee=target_emp)

    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        instance = self.get_object()
        user = request.user
        u_email = str(getattr(user, "email", "")).lower()
        u_name = str(getattr(user, "name", "")).lower()
        emp_match = (
            (bool(u_email) and instance.employee.email.lower() == u_email)
            or (bool(u_name) and instance.employee.name.lower() == u_name)
        )
        is_admin = bool(getattr(user, "is_superuser", False) or (getattr(getattr(user, "role", None), "name", "") == "Administrator"))
        if emp_match and not is_admin:
            return Response(
                {"detail": "Self-approval is prohibited. Leave requests must be approved by another manager or administrator."},
                status=status.HTTP_403_FORBIDDEN,
            )

        instance.status = "Approved"
        instance.approver_name = getattr(request.user, "name", "") or getattr(request.user, "email", "Manager")
        instance.save(update_fields=["status", "approver_name", "updated_at"])
        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="reject")
    def reject(self, request, pk=None):
        instance = self.get_object()
        instance.status = "Rejected"
        instance.approver_name = request.user.name or request.user.email
        instance.save(update_fields=["status", "approver_name", "updated_at"])
        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="complete")
    def complete(self, request, pk=None):
        instance = self.get_object()
        instance.status = "Completed"
        instance.save(update_fields=["status", "updated_at"])
        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)


class PayrollRunViewSet(HRModelViewSet):
    """CRUD ViewSet for monthly payroll runs with approval workflow."""

    queryset = PayrollRun.objects.select_related("payment_account", "journal_entry").prefetch_related("slips").all()
    serializer_class = PayrollRunSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Payroll"
    action_permissions_map = {
        "advance_status": "Edit",
        "generate_monthly": "Create",
    }

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            raise NotFound(f"Payroll run '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    @action(detail=True, methods=["post"], url_path="advance_status")
    def advance_status(self, request, pk=None):
        from apps.finance.models import Account
        from apps.finance.services import post_payroll_run_to_gl

        target = self.get_object()
        flow = ["Draft", "Review", "Approved", "Processed"]

        payment_acct_param = request.data.get("payment_account") if isinstance(request.data, dict) else None
        selected_account = None
        if payment_acct_param:
            param_str = str(payment_acct_param).strip()
            if param_str.isdigit():
                selected_account = Account.objects.filter(pk=int(param_str), is_active=True).first()
            if selected_account is None:
                selected_account = Account.objects.filter(code=param_str, is_active=True).first()

        with transaction.atomic():
            instance = PayrollRun.objects.select_for_update().get(pk=target.pk)
            try:
                curr_idx = flow.index(instance.status)
            except ValueError:
                curr_idx = 0

            if curr_idx < len(flow) - 1:
                next_status = flow[curr_idx + 1]
                instance.status = next_status
                if next_status == "Processed":
                    instance.processed_date = timezone.now().date()
                    instance.processed_by = getattr(request.user, "name", "") or getattr(request.user, "email", "")
                    if selected_account is not None:
                        instance.payment_account = selected_account
                    jv = post_payroll_run_to_gl(
                        instance,
                        payment_account=selected_account or instance.payment_account,
                        user=request.user,
                    )
                    if jv is not None:
                        instance.journal_entry = jv
                        if instance.payment_account is None:
                            credit_line = jv.lines.filter(credit_amount__gt=0, account__account_type="Assets").select_related("account").first()
                            if credit_line:
                                instance.payment_account = credit_line.account
                    instance.save(
                        update_fields=[
                            "status",
                            "processed_date",
                            "processed_by",
                            "payment_account",
                            "journal_entry",
                            "updated_at",
                        ]
                    )
                    yr, mo = _parse_payroll_year_month(instance.month)
                    month_end = dt.date(yr, mo, calendar.monthrange(yr, mo)[1])
                    emp_ids = list(instance.slips.values_list("employee_id", flat=True))
                    if emp_ids:
                        ExpenseClaim.objects.filter(
                            employee_id__in=emp_ids,
                            status="Approved",
                            settlement_mode="Salary Payroll",
                            payroll_run__isnull=True,
                            expense_date__lte=month_end,
                        ).update(status="Paid", payroll_run=instance)
                else:
                    instance.save(update_fields=["status", "updated_at"])

        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["post"], url_path="generate_monthly")
    def generate_monthly(self, request):
        """
        Generate or recalculate monthly payroll slips for all active employees.
        Calculates working days, LOP deductions from AttendanceRecord (Absent, Half Day)
        and approved LeaveRequest (LOP leave days), includes approved TravelClaim allowances,
        applies Kerala statutory deductions (PF, ESI, PT, TDS), and updates PayrollRun atomically.
        """
        month_str = request.data.get("month") or timezone.now().strftime("%B %Y")
        year, month_num = _parse_payroll_year_month(month_str)

        with transaction.atomic():
            code = f"PR-{year}-{month_num:02d}"
            # select_for_update cannot lock nonexistent rows; serialize uncreated-month creation on PostgreSQL.
            _acquire_payroll_month_lock(code)

            payroll_run = (
                PayrollRun.objects.select_for_update()
                .filter(Q(code=code) | Q(month__iexact=month_str))
                .first()
            )
            if not payroll_run:
                payroll_run = PayrollRun.objects.create(
                    code=code,
                    month=month_str,
                    status="Draft",
                    gross_amount=Decimal("0.00"),
                    deductions_amount=Decimal("0.00"),
                    net_amount=Decimal("0.00"),
                    total_employees=0,
                )

            active_emps = Employee.objects.filter(is_active=True).order_by("code")
            hr_policy = get_hr_policy_data()
            late_enabled = bool(hr_policy.get("late_deduction_enabled", True))
            late_grace = int(hr_policy.get("late_grace_minutes") or 5)
            late_mode = str(hr_policy.get("late_deduction_mode") or "per_minute")
            late_fixed_rate = float(hr_policy.get("late_fixed_rate_per_minute") or 5.0)
            sandwich_enabled = bool(hr_policy.get("sandwich_leave_enabled", False))
            sandwich_weekly = bool(hr_policy.get("sandwich_apply_weekly_off", True))
            sandwich_holidays = bool(hr_policy.get("sandwich_apply_holidays", True))
            weekly_off_names = {str(w).strip().lower() for w in (hr_policy.get("weekly_off_days") or ["Sunday"])}

            _, days_in_month = calendar.monthrange(year, month_num)
            month_start = dt.date(year, month_num, 1)
            month_end = dt.date(year, month_num, days_in_month)
            holiday_dates = set(
                Holiday.objects.filter(is_active=True, date__gte=month_start - dt.timedelta(days=3), date__lte=month_end + dt.timedelta(days=3))
                .values_list("date", flat=True)
            )
            # Pre-aggregate approved travel allowances in one query to avoid N+1 lookups
            travel_map = {
                row["employee_id"]: float(row["total"] or 0)
                for row in (
                    TravelClaim.objects.filter(
                        claim_date__year=year,
                        claim_date__month=month_num,
                        status__in=["Approved", "Paid"],
                    )
                    .values("employee_id")
                    .annotate(total=Sum("allowance"))
                )
            }
            # Pre-aggregate approved company-expense reimbursements eligible up to month_end
            expense_map = {
                row["employee_id"]: float(row["total"] or 0)
                for row in (
                    ExpenseClaim.objects.filter(
                        Q(status="Approved", settlement_mode="Salary Payroll", payroll_run__isnull=True, expense_date__lte=month_end)
                        | Q(payroll_run=payroll_run, status__in=["Approved", "Paid"], settlement_mode="Salary Payroll")
                    )
                    .values("employee_id")
                    .annotate(total=Sum("amount"))
                )
            }
            total_gross = Decimal("0.00")
            total_deductions = Decimal("0.00")
            total_net = Decimal("0.00")

            for emp in active_emps:
                basic = float(emp.basic_salary or 0)
                role_alw = float(emp.role_allowance or 0)
                hra = float(emp.hra or 0)
                conveyance = float(emp.conveyance or 0)
                special = float(emp.special_allowance or 0)
                gross = float(emp.gross_salary or (basic + role_alw + hra + conveyance + special))
                if gross <= 0 and (basic + role_alw + hra + conveyance + special) > 0:
                    gross = basic + role_alw + hra + conveyance + special

                # Attendance records for month
                att_qs = AttendanceRecord.objects.filter(
                    employee=emp,
                    date__year=year,
                    date__month=month_num
                )
                _apply_auto_checkout_if_due(list(att_qs), hr_policy)
                absent_days = att_qs.filter(status="Absent").count()
                half_days = att_qs.filter(status="Half Day").count()
                att_lop = float(absent_days) + (float(half_days) * 0.5)
                emp_ot_hours = sum(float(r.ot_hours or 0) for r in att_qs)

                # Late minutes sum (stored late_minutes or derived from check_in vs shift_start for status=Late)
                emp_late_mins = 0
                if late_enabled:
                    shift_str = (emp.shift_start or "09:30").strip()
                    try:
                        sh_h, sh_m = [int(p) for p in shift_str.split(":")[:2]]
                        shift_total_m = sh_h * 60 + sh_m
                    except Exception:
                        shift_total_m = 9 * 60 + 30
                    for rec in att_qs:
                        if rec.late_minutes and rec.late_minutes > 0:
                            emp_late_mins += int(rec.late_minutes)
                        elif rec.status == "Late" and rec.check_in and ":" in rec.check_in:
                            try:
                                ch, cm = [int(p) for p in rec.check_in.split(":")[:2]]
                                diff = (ch * 60 + cm) - shift_total_m
                                if diff > late_grace:
                                    emp_late_mins += diff
                            except Exception:
                                pass

                # Approved LOP leaves for month
                leave_qs = LeaveRequest.objects.filter(
                    employee=emp,
                    status__in=["Approved", "Completed"],
                    leave_type__in=["LOP", "Unpaid"],
                    from_date__year=year,
                    from_date__month=month_num
                )
                leave_lop = sum(float(leave_req.days) for leave_req in leave_qs)

                # Sandwich Leave rule: off-days/holidays sandwiched between leave/absent days count as LOP
                sandwich_lop = 0.0
                if sandwich_enabled and (sandwich_weekly or sandwich_holidays):
                    non_working_absent_dates: set[dt.date] = set(
                        att_qs.filter(status="Absent").values_list("date", flat=True)
                    )
                    all_emp_leaves = LeaveRequest.objects.filter(
                        employee=emp,
                        status__in=["Approved", "Completed"],
                        to_date__gte=month_start - dt.timedelta(days=5),
                        from_date__lte=month_end + dt.timedelta(days=5),
                    )
                    for lv in all_emp_leaves:
                        cur = lv.from_date
                        while cur <= lv.to_date:
                            non_working_absent_dates.add(cur)
                            cur += dt.timedelta(days=1)

                    def _is_off_day(d: dt.date) -> bool:
                        is_wk = sandwich_weekly and (d.strftime("%A").lower() in weekly_off_names)
                        is_hol = sandwich_holidays and (d in holiday_dates)
                        return is_wk or is_hol

                    d_idx = 1
                    while d_idx <= days_in_month:
                        cur_d = dt.date(year, month_num, d_idx)
                        if _is_off_day(cur_d) and cur_d not in non_working_absent_dates:
                            block = [cur_d]
                            nxt = d_idx + 1
                            while nxt <= days_in_month and _is_off_day(dt.date(year, month_num, nxt)):
                                block.append(dt.date(year, month_num, nxt))
                                nxt += 1
                            day_before = cur_d - dt.timedelta(days=1)
                            day_after = block[-1] + dt.timedelta(days=1)
                            if day_before in non_working_absent_dates and day_after in non_working_absent_dates:
                                sandwich_lop += float(len(block))
                            d_idx = nxt
                        else:
                            d_idx += 1

                total_lop = min(30.0, att_lop + leave_lop + sandwich_lop)
                paid_days = max(0.0, 30.0 - total_lop)

                # Pro-rated earnings based on paid days + approved travel allowance
                rate_ratio = paid_days / 30.0
                earned_basic = round(basic * rate_ratio, 2)
                earned_role = round(role_alw * rate_ratio, 2)
                earned_hra = round(hra * rate_ratio, 2)
                earned_conveyance = round(conveyance * rate_ratio, 2)
                earned_special = round(special * rate_ratio, 2)
                approved_ta = round(travel_map.get(emp.pk, 0.0), 2)
                approved_reimb = round(expense_map.get(emp.pk, 0.0), 2)
                ot_enabled = bool(hr_policy.get("overtime_enabled", True))
                ot_mode = str(hr_policy.get("overtime_rate_mode") or "multiplier")
                ot_mult = float(hr_policy.get("overtime_rate_multiplier") or 1.5)
                ot_fixed_hr = float(hr_policy.get("overtime_fixed_hourly_rate") or 100.0)
                overtime_pay = 0.0
                if ot_enabled and emp_ot_hours > 0 and gross > 0:
                    if ot_mode == "fixed_hourly":
                        overtime_pay = round(emp_ot_hours * ot_fixed_hr, 2)
                    else:
                        overtime_pay = round(emp_ot_hours * (gross / (30.0 * 8.0)) * ot_mult, 2)

                lop_deduction = round(gross * (total_lop / 30.0), 2)
                earned_salary = round(gross - lop_deduction, 2)
                earned_gross = round(earned_salary + overtime_pay + approved_ta + approved_reimb, 2)

                # Minute-based late salary deduction
                late_deduction = 0.0
                if late_enabled and emp_late_mins > 0 and gross > 0:
                    if late_mode == "fixed_per_minute":
                        late_deduction = round(late_fixed_rate * emp_late_mins, 2)
                    else:
                        per_minute_rate = gross / (30.0 * 480.0)
                        late_deduction = round(per_minute_rate * emp_late_mins, 2)

                # Statutory deductions
                pf = (
                    round(min(earned_basic, 15000.0) * 0.12, 2)
                    if (emp.pf_applicable and earned_basic > 0)
                    else 0.0
                )
                esi = (
                    round(earned_salary * 0.0075, 2)
                    if (emp.esi_applicable and earned_salary > 0 and gross <= 21000.0)
                    else 0.0
                )
                pt = 208.0 if (gross > 20000.0 and earned_salary > 10000.0) else 0.0
                tds = round((earned_salary - 62500.0) * 0.1, 2) if earned_salary > 62500.0 else 0.0
                emp_deductions = round(min(earned_gross, pf + esi + pt + tds + late_deduction), 2)
                net = max(0.0, round(earned_gross - emp_deductions, 2))

                clean_emp_code = (emp.code or str(emp.pk)).replace("EMP-", "")
                slip_code = f"PS-{year}{month_num:02d}-{clean_emp_code}"
                slip_defaults = {
                    "code": slip_code,
                    "employee": emp,
                    "payroll_run": payroll_run,
                    "month": payroll_run.month,
                    "working_days": round(paid_days),
                    "lop_days": round(total_lop),
                    "sandwich_lop_days": Decimal(str(round(sandwich_lop, 1))),
                    "basic": Decimal(str(earned_basic)),
                    "role_allowance": Decimal(str(earned_role)),
                    "hra": Decimal(str(earned_hra)),
                    "conveyance": Decimal(str(earned_conveyance)),
                    "special": Decimal(str(earned_special)),
                    "overtime": Decimal(str(overtime_pay)),
                    "ta": Decimal(str(approved_ta)),
                    "reimbursement": Decimal(str(approved_reimb)),
                    "adjust": Decimal("0.00"),
                    "late_minutes": emp_late_mins,
                    "late_deduction": Decimal(str(late_deduction)),
                    "pf": Decimal(str(pf)),
                    "esi": Decimal(str(esi)),
                    "pt": Decimal(str(pt)),
                    "tds": Decimal(str(tds)),
                    "advance": Decimal("0.00"),
                    "gross": Decimal(str(earned_gross)),
                    "deductions": Decimal(str(emp_deductions)),
                    "net": Decimal(str(net)),
                }
                existing_slip = (
                    PayrollSlip.objects.select_for_update()
                    .filter(Q(code=slip_code) | Q(payroll_run=payroll_run, employee=emp))
                    .first()
                )
                if existing_slip:
                    for field, val in slip_defaults.items():
                        if field != "code":
                            setattr(existing_slip, field, val)
                    existing_slip.save()
                else:
                    PayrollSlip.objects.create(**slip_defaults)

                total_gross += Decimal(str(earned_gross))
                total_deductions += Decimal(str(emp_deductions))
                total_net += Decimal(str(net))

            payroll_run.total_employees = active_emps.count()
            payroll_run.gross_amount = total_gross
            payroll_run.deductions_amount = total_deductions
            payroll_run.net_amount = total_net
            payroll_run.save(update_fields=["total_employees", "gross_amount", "deductions_amount", "net_amount", "updated_at"])

            serializer = self.get_serializer(payroll_run)
            return Response(serializer.data, status=status.HTTP_200_OK)


class PayrollSlipViewSet(TabularExportMixin, HRModelViewSet):
    """CRUD ViewSet for employee payslips."""

    queryset = PayrollSlip.objects.select_related("employee", "employee__department", "employee__designation", "payroll_run").all()
    serializer_class = PayrollSlipSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Payroll"
    action_permissions_map = {"pdf": "View", "send_email": "Edit"}
    export_title = "Payroll Register & Statutory Breakdown"
    export_filename = "payroll_slips"
    export_headers = [
        "Slip Code",
        "Month",
        "Emp Code",
        "Employee Name",
        "Department",
        "Basic",
        "Gross",
        "PF",
        "ESI",
        "PT",
        "TDS",
        "Total Deductions",
        "Net Pay",
    ]
    export_landscape = True

    def get_export_rows(self, queryset):
        return [
            [
                s.code,
                s.month,
                s.employee.code if s.employee else "",
                s.employee.name if s.employee else "",
                s.employee.department.name if s.employee and s.employee.department else "",
                s.basic or Decimal("0.00"),
                s.gross or Decimal("0.00"),
                s.pf or Decimal("0.00"),
                s.esi or Decimal("0.00"),
                s.pt or Decimal("0.00"),
                s.tds or Decimal("0.00"),
                s.deductions or Decimal("0.00"),
                s.net or Decimal("0.00"),
            ]
            for s in queryset
        ]

    @action(detail=True, methods=["get"], url_path="pdf")
    def pdf(self, request, pk=None):
        s = self.get_object()
        paper = (request.query_params.get("paper") or "A4").upper()
        emp = s.employee
        party_lines = [emp.name] if emp else ["-"]
        if emp:
            party_lines.append(f"Employee ID: {emp.code}")
            dept = emp.department.name if emp.department else ""
            desig = emp.designation.title if emp.designation else ""
            if dept or desig:
                party_lines.append(" · ".join(p for p in [dept, desig] if p))
        gross_val = Decimal(str(s.gross or 0))
        def _pct_lbl(name: str, amt) -> str:
            if gross_val <= Decimal("0") or not amt:
                return name
            pct = (Decimal(str(amt)) * Decimal("100")) / gross_val
            return f"{name} ({pct:.0f}%)"

        pf_label = "Provident Fund (PF - Exempt)" if (emp and emp.pf_applicable is False) else "Provident Fund (PF 12%)"
        esi_label = "ESI (Exempt)" if (emp and emp.esi_applicable is False) else "ESI (0.75%)"
        earnings_deductions = [
            [_pct_lbl("Basic Salary", s.basic), fmt_inr_pdf(s.basic), pf_label, fmt_inr_pdf(s.pf)],
            [
                f"Role Allowance ({emp.designation.title})" if (emp and emp.designation) else "Role Allowance",
                fmt_inr_pdf(s.role_allowance),
                esi_label,
                fmt_inr_pdf(s.esi),
            ],
            [_pct_lbl("House Rent Allowance (HRA)", s.hra), fmt_inr_pdf(s.hra), "Professional Tax (PT)", fmt_inr_pdf(s.pt)],
            [_pct_lbl("Conveyance", s.conveyance), fmt_inr_pdf(s.conveyance), "Income Tax (TDS)", fmt_inr_pdf(s.tds)],
            [
                _pct_lbl("Special Allowance", s.special),
                fmt_inr_pdf(s.special),
                f"Late Penalty ({s.late_minutes} min)" if s.late_minutes else "Late Penalty",
                fmt_inr_pdf(s.late_deduction),
            ],
            ["Overtime & Travel Allowance", fmt_inr_pdf((s.overtime or 0) + (s.ta or 0)), "Salary Advance", fmt_inr_pdf(s.advance)],
        ]
        if s.reimbursement:
            reimb_qs = ExpenseClaim.objects.filter(
                employee=emp,
                settlement_mode="Salary Payroll",
            ).filter(
                Q(payroll_run=s.payroll_run, status="Paid") | Q(status="Approved", payroll_run__isnull=True)
            )
            claim_codes = ", ".join(c.code for c in reimb_qs[:6])
            reimb_label = f"Expense Reimbursements ({claim_codes})" if claim_codes else "Expense Reimbursements (Bills)"
            earnings_deductions.append([reimb_label, fmt_inr_pdf(s.reimbursement), "-", "-"])
        if s.adjust:
            earnings_deductions.append(["Adjustments", fmt_inr_pdf(s.adjust), "-", "-"])
        return build_document_pdf_response(
            doc_title="Payslip",
            doc_number=s.code,
            doc_date=s.month,
            status_label=s.payroll_run.status if s.payroll_run else "Generated",
            party_heading="Employee",
            party_lines=party_lines,
            meta_pairs=[
                ("Pay Period", s.month),
                ("Working Days", str(s.working_days)),
                ("LOP Days", f"{s.lop_days} (Sandwich: {s.sandwich_lop_days})" if s.sandwich_lop_days else str(s.lop_days)),
                ("Bank", emp.bank_name if emp and emp.bank_name else "-"),
            ],
            columns=[("Earnings", 2.8, "left"), ("Amount", 1.7, "right"), ("Deductions", 2.8, "left"), ("Amount", 1.7, "right")],
            line_rows=earnings_deductions,
            totals_rows=[
                ("Gross Earnings", fmt_inr_pdf(s.gross), False),
                ("Total Deductions", fmt_inr_pdf(s.deductions), False),
                ("Net Take-Home Pay", fmt_inr_pdf(s.net), True),
            ],
            filename=f"{s.code}_payslip.pdf",
            paper_size=paper,
        )

    @action(detail=True, methods=["post"], url_path="send-email")
    def send_email(self, request, pk=None):
        slip = self.get_object()
        res = send_payroll_slip_email(slip, request_user=request.user)
        if res.get("success"):
            return Response(res, status=status.HTTP_200_OK)
        return Response(res, status=status.HTTP_400_BAD_REQUEST)

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            raise NotFound(f"Payroll slip '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user

        is_hr_manager = is_hr_admin_user(user, extra_roles=["Payroll Manager"])
        if not is_hr_manager:
            user_emp = get_user_employee(user)
            if user_emp:
                qs = qs.filter(employee=user_emp)
            else:
                qs = qs.none()

        month = self.request.query_params.get("month")
        emp = self.request.query_params.get("employee")
        if month:
            qs = qs.filter(month=month)
        if emp and is_hr_manager:
            if str(emp).isdigit():
                qs = qs.filter(employee_id=emp)
            else:
                qs = qs.filter(employee__code__iexact=emp)
        return qs


class SalaryRevisionViewSet(TabularExportMixin, viewsets.ReadOnlyModelViewSet):
    """Read-only ViewSet with export for employee salary revision history."""

    queryset = SalaryRevision.objects.select_related("employee").all()
    serializer_class = SalaryRevisionSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Payroll"
    export_title = "Salary Revision History"
    export_filename = "salary_history"
    export_headers = ["Emp Code", "Employee Name", "Effective Date", "Change", "Previous Gross", "New Gross", "Approved By"]

    def get_export_rows(self, queryset):
        return [
            [
                r.employee.code if r.employee else "",
                r.employee.name if r.employee else "",
                r.effective_date,
                r.change_type,
                r.previous_gross,
                r.new_gross,
                r.approved_by,
            ]
            for r in queryset
        ]

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        is_hr_manager = is_hr_admin_user(user, extra_roles=["Payroll Manager"])
        if not is_hr_manager:
            user_emp = get_user_employee(user)
            if user_emp:
                qs = qs.filter(employee=user_emp)
            else:
                qs = qs.none()
        return qs


class TravelClaimViewSet(TabularExportMixin, HRModelViewSet):
    """CRUD ViewSet for travel and mileage claims with approval actions."""

    queryset = TravelClaim.objects.select_related("employee").all()
    serializer_class = TravelClaimSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_module = "Employees"
    action_permissions_map = {
        "approve": "Approve",
        "reject": "Approve",
    }
    export_title = "Travel & Mileage Claims"
    export_filename = "travel_claims"
    export_headers = ["Code", "Date", "Employee", "From", "To", "Distance (km)", "Rate/km", "Allowance", "Status"]
    export_landscape = True

    def get_export_rows(self, queryset):
        return [
            [
                tc.code,
                tc.claim_date,
                tc.employee.name if tc.employee else "",
                tc.from_location,
                tc.to_location,
                tc.km or Decimal("0.0"),
                tc.rate_per_km or Decimal("0.00"),
                tc.allowance or Decimal("0.00"),
                tc.status,
            ]
            for tc in queryset
        ]

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            raise NotFound(f"Travel claim '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        status_val = self.request.query_params.get("status")
        emp = self.request.query_params.get("employee")
        my_only = self.request.query_params.get("my") in ["true", "1", True]

        is_hr_manager = is_hr_admin_user(user)
        if my_only or not is_hr_manager:
            user_emp = get_user_employee(user)
            if user_emp:
                qs = qs.filter(employee=user_emp)
            elif not is_hr_manager:
                qs = qs.none()

        if status_val:
            qs = qs.filter(status=status_val)
        if emp and is_hr_manager:
            if str(emp).isdigit():
                qs = qs.filter(employee_id=emp)
            else:
                qs = qs.filter(employee__code__iexact=emp)
        return qs

    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        instance = self.get_object()
        if _is_same_employee(request.user, instance.employee):
            return Response(
                {"detail": "Self-approval is prohibited. Travel claims must be approved by another manager or administrator."},
                status=status.HTTP_403_FORBIDDEN,
            )

        with transaction.atomic():
            instance = TravelClaim.objects.select_for_update(of=("self",)).select_related("employee").get(pk=instance.pk)
            instance.status = "Approved"
            instance.save(update_fields=["status", "updated_at"])

            # Auto-credit approved allowance to employee's monthly PayrollSlip
            _sync_draft_slip_additions(instance.employee, instance.claim_date)

        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="reject")
    def reject(self, request, pk=None):
        instance = self.get_object()
        if _is_same_employee(request.user, instance.employee):
            return Response(
                {"detail": "Self-rejection is prohibited. Travel claims must be reviewed by another manager or administrator."},
                status=status.HTTP_403_FORBIDDEN,
            )

        with transaction.atomic():
            instance = TravelClaim.objects.select_for_update().get(pk=instance.pk)
            instance.status = "Rejected"
            instance.save(update_fields=["status", "updated_at"])
        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)


def _can_approve_expenses(user: Any) -> bool:
    """Return True if user holds HR Admin role OR Approve permission on Payroll/Employees/Accounting."""
    if is_hr_admin_user(user, extra_roles=["Payroll Manager", "Accountant", "Accounts & Finance Manager"]):
        return True
    role = getattr(user, "role", None)
    matrix = getattr(role, "matrix", {}) if role else {}
    if not isinstance(matrix, dict):
        return False
    return any(
        isinstance(matrix.get(mod), dict) and bool(matrix[mod].get("Approve", False))
        for mod in ("Payroll", "Employees", "Accounting")
    )


class ExpenseClaimViewSet(TabularExportMixin, HRModelViewSet):
    """CRUD ViewSet for out-of-pocket company expense bill claims reimbursed via payroll or direct GL payout."""

    queryset = ExpenseClaim.objects.select_related("employee", "payroll_run", "payment_account", "journal_entry").all()
    serializer_class = ExpenseClaimSerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["Attendance", "Employees", "Payroll", "Accounting"]
    action_permissions_map = {
        "approve": "Approve",
        "reject": "Approve",
        "issue_voucher": "Approve",
        "pay_now": "Approve",
        "voucher_pdf": "View",
    }

    def get_permissions(self):
        # Approval, rejection, voucher issue & direct GL payout strictly require Approve permission on Accounting/Payroll/Employees.
        if getattr(self, "action", None) in ("approve", "reject", "issue_voucher", "pay_now"):
            self.erp_modules = ["Accounting", "Payroll", "Employees"]
        else:
            self.erp_modules = ["Attendance", "Employees", "Payroll", "Accounting"]
        return super().get_permissions()
    export_title = "Employee Company Expense Claims"
    export_filename = "expense_claims"
    export_headers = [
        "Code",
        "Date",
        "Time",
        "Employee",
        "Category",
        "Item / Reason",
        "Amount",
        "Status",
        "Settlement / Voucher",
    ]
    export_landscape = True

    def get_export_rows(self, queryset):
        return [
            [
                c.code,
                c.expense_date,
                c.expense_time or "-",
                c.employee.name if c.employee else "",
                c.category,
                c.title,
                c.amount or Decimal("0.00"),
                c.status,
                c.journal_entry.entry_number if c.journal_entry else (c.payroll_run.code if c.payroll_run else "-"),
            ]
            for c in queryset
        ]

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if str(lookup).isdigit():
            obj = queryset.filter(pk=lookup).first()
        else:
            obj = queryset.filter(code__iexact=lookup).first()
        if not obj:
            raise NotFound(f"Expense claim '{lookup}' not found.")
        self.check_object_permissions(self.request, obj)
        return obj

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        status_val = self.request.query_params.get("status")
        category_val = self.request.query_params.get("category")
        month_val = self.request.query_params.get("month")
        emp = self.request.query_params.get("employee")
        q = self.request.query_params.get("q")
        my_only = self.request.query_params.get("my") in ["true", "1", True]

        is_hr_manager = _can_approve_expenses(user)
        if my_only or not is_hr_manager:
            user_emp = get_user_employee(user)
            if user_emp:
                qs = qs.filter(employee=user_emp)
            elif not is_hr_manager:
                qs = qs.none()

        if status_val:
            qs = qs.filter(status=status_val)
        if category_val:
            qs = qs.filter(category=category_val)
        if month_val and "-" in month_val:
            bits = month_val.split("-")
            if bits[0].isdigit() and bits[1].isdigit():
                qs = qs.filter(expense_date__year=int(bits[0]), expense_date__month=int(bits[1]))
        if emp and is_hr_manager:
            if str(emp).isdigit():
                qs = qs.filter(employee_id=emp)
            else:
                qs = qs.filter(employee__code__iexact=emp)
        if q:
            qs = qs.filter(
                Q(code__icontains=q)
                | Q(title__icontains=q)
                | Q(notes__icontains=q)
                | Q(category__icontains=q)
                | Q(employee__name__icontains=q)
                | Q(employee__code__icontains=q)
            )
        return qs

    def perform_create(self, serializer):
        if not _can_approve_expenses(self.request.user):
            user_emp = get_user_employee(self.request.user)
            if user_emp:
                serializer.save(employee=user_emp)
                return
        serializer.save()

    def perform_update(self, serializer):
        if serializer.instance.status != "Submitted":
            raise ValidationError("Only Submitted expense claims can be edited.")
        serializer.save()

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if instance.status in ("Approved", "Paid"):
            return Response(
                {"detail": f"Cannot delete an {instance.status.lower()} expense claim."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="approve")
    def approve(self, request, pk=None):
        instance = self.get_object()
        if _is_same_employee(request.user, instance.employee):
            return Response(
                {"detail": "Self-approval is prohibited. Expense claims must be approved by another manager or administrator."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if instance.status == "Paid":
            return Response(
                {"detail": "This expense claim is already settled in a processed payroll run."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            instance = ExpenseClaim.objects.select_for_update(of=("self",)).select_related("employee").get(pk=instance.pk)
            instance.status = "Approved"
            instance.settlement_mode = "Salary Payroll"
            instance.approved_by = getattr(request.user, "name", "") or getattr(request.user, "email", "") or str(request.user)
            instance.approved_at = timezone.now()
            instance.rejection_reason = ""
            instance.save(update_fields=["status", "settlement_mode", "approved_by", "approved_at", "rejection_reason", "updated_at"])
            _sync_draft_slip_additions(instance.employee, instance.expense_date)

        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="issue-voucher")
    def issue_voucher(self, request, pk=None):
        """Approve claim for direct Cash/Bank voucher payout outside monthly payroll."""
        from apps.finance.models import FinanceSequence

        instance = self.get_object()
        if _is_same_employee(request.user, instance.employee):
            return Response(
                {"detail": "Self-approval is prohibited. Another manager must issue a payment voucher."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if instance.status == "Paid" or instance.payroll_run_id is not None:
            return Response(
                {"detail": "This expense claim is already settled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            instance = ExpenseClaim.objects.select_for_update().select_related("employee").get(pk=instance.pk)
            if not instance.voucher_code:
                instance.voucher_code = FinanceSequence.next_code("VCH")
            instance.status = "Voucher Issued"
            instance.settlement_mode = "Instant Voucher"
            instance.approved_by = getattr(request.user, "name", "") or getattr(request.user, "email", "") or str(request.user)
            instance.approved_at = timezone.now()
            instance.rejection_reason = ""
            instance.save(
                update_fields=[
                    "status",
                    "settlement_mode",
                    "voucher_code",
                    "approved_by",
                    "approved_at",
                    "rejection_reason",
                    "updated_at",
                ]
            )
            _sync_draft_slip_additions(instance.employee, instance.expense_date)

        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="reject")
    def reject(self, request, pk=None):
        instance = self.get_object()
        if _is_same_employee(request.user, instance.employee):
            return Response(
                {"detail": "Self-rejection is prohibited. Expense claims must be reviewed by another manager or administrator."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if instance.status == "Paid":
            return Response(
                {"detail": "Cannot reject an expense claim that has already been paid in payroll."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        reason = ""
        if isinstance(request.data, dict):
            reason = str(request.data.get("reason") or request.data.get("rejection_reason") or "").strip()

        with transaction.atomic():
            instance = ExpenseClaim.objects.select_for_update(of=("self",)).select_related("employee").get(pk=instance.pk)
            instance.status = "Rejected"
            instance.rejection_reason = reason[:255]
            instance.save(update_fields=["status", "rejection_reason", "updated_at"])
            _sync_draft_slip_additions(instance.employee, instance.expense_date)

        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="pay-now")
    def pay_now(self, request, pk=None):
        """Immediately pay out an ExpenseClaim from Cash/Bank and post a balanced GL payment voucher."""
        from apps.finance.models import Account, FinanceSequence
        from apps.finance.services import post_expense_claim_to_gl

        instance = self.get_object()
        if _is_same_employee(request.user, instance.employee):
            return Response(
                {"detail": "Self-payout is prohibited. Another authorized Accounts/HR officer must settle this claim."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if instance.status == "Paid":
            return Response(
                {"detail": "This expense claim is already marked Paid."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if instance.status not in ("Submitted", "Approved", "Voucher Issued"):
            return Response(
                {"detail": f"Cannot pay claim in '{instance.status}' status."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if instance.payroll_run_id is not None:
            return Response(
                {"detail": "This expense claim is already attached to a Payroll Run."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        acct_param = request.data.get("payment_account") if isinstance(request.data, dict) else None
        selected_account = None
        if acct_param not in (None, ""):
            param_str = str(acct_param).strip()
            if param_str.isdigit():
                selected_account = Account.objects.filter(
                    pk=int(param_str), account_type="Assets", is_group=False, is_active=True
                ).first()
            if selected_account is None:
                selected_account = Account.objects.filter(
                    code=param_str, account_type="Assets", is_group=False, is_active=True
                ).first()
            if selected_account is None:
                return Response(
                    {"detail": "Invalid Cash/Bank payment account."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        with transaction.atomic():
            instance = ExpenseClaim.objects.select_for_update(of=("self",)).select_related("employee").get(pk=instance.pk)
            if instance.status not in ("Submitted", "Approved", "Voucher Issued") or instance.payroll_run_id is not None:
                return Response(
                    {"detail": "Claim status changed before payment completed."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not instance.voucher_code:
                instance.voucher_code = FinanceSequence.next_code("VCH")
            instance.settlement_mode = "Instant Voucher"
            if not instance.approved_by:
                instance.approved_by = getattr(request.user, "name", "") or getattr(request.user, "email", "") or str(request.user)
                instance.approved_at = timezone.now()
            jv = post_expense_claim_to_gl(
                instance,
                payment_account=selected_account,
                user=request.user,
            )
            instance.status = "Paid"
            instance.paid_at = timezone.now()
            if selected_account is not None:
                instance.payment_account = selected_account
            elif jv is not None:
                cr = jv.lines.filter(credit_amount__gt=0, account__account_type="Assets").select_related("account").first()
                if cr:
                    instance.payment_account = cr.account
            if jv is not None:
                instance.journal_entry = jv
            instance.save(
                update_fields=[
                    "status",
                    "settlement_mode",
                    "voucher_code",
                    "approved_by",
                    "approved_at",
                    "paid_at",
                    "payment_account",
                    "journal_entry",
                    "updated_at",
                ]
            )
            _sync_draft_slip_additions(instance.employee, instance.expense_date)

        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="voucher-pdf")
    def voucher_pdf(self, request, pk=None):
        """Render printable Petty Cash / Expense Claim Voucher PDF (A4/A5)."""
        c = self.get_object()
        paper = (request.query_params.get("paper") or "A4").upper()
        emp = c.employee
        party_lines = [emp.name] if emp else ["-"]
        if emp:
            party_lines.append(f"Employee ID: {emp.code}")
            if emp.department:
                party_lines.append(f"Department: {emp.department.name}")
        return build_document_pdf_response(
            doc_title="Expense Claim Voucher",
            doc_number=c.voucher_code or c.code,
            doc_date=str(c.expense_date),
            status_label=f"{c.status} ({c.settlement_mode})",
            party_heading="Claimant Employee",
            party_lines=party_lines,
            meta_pairs=[
                ("Claim Code", c.code),
                ("Voucher No.", c.voucher_code or "-"),
                ("Settlement Mode", c.settlement_mode),
                ("GL Entry", c.journal_entry.entry_number if c.journal_entry else (c.payroll_run.code if c.payroll_run else "Pending")),
                ("Approved By", c.approved_by or "-"),
            ],
            columns=[("#", 0.5, "right"), ("Category", 2.0, "left"), ("Item / Purpose", 4.5, "left"), ("Amount", 1.7, "right")],
            line_rows=[["1", c.category, c.title + (f" — {c.notes}" if c.notes else ""), fmt_inr_pdf(c.amount)]],
            totals_rows=[("Total Claim Amount", fmt_inr_pdf(c.amount), True)],
            filename=f"{c.voucher_code or c.code}_voucher.pdf",
            notes=c.notes or "Authorized petty cash / company expense reimbursement voucher.",
            paper_size=paper,
        )


class HolidayViewSet(viewsets.ModelViewSet):
    """
    CRUD ViewSet for Holiday Calendar with sample CSV download and bulk CSV upload.
    """

    queryset = Holiday.objects.select_related("branch").all()
    serializer_class = HolidaySerializer
    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["Attendance", "Payroll", "Employees", "Settings"]

    def get_queryset(self):
        qs = super().get_queryset()
        year = self.request.query_params.get("year")
        month = self.request.query_params.get("month")
        if year and str(year).isdigit():
            qs = qs.filter(date__year=int(year))
        if month and str(month).isdigit():
            qs = qs.filter(date__month=int(month))
        return qs

    @action(detail=False, methods=["get"], url_path="sample-csv")
    def sample_csv(self, request):
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["date", "name", "holiday_type", "description"])
        writer.writerow(["2026-01-26", "Republic Day", "Public", "National Holiday"])
        writer.writerow(["2026-08-15", "Independence Day", "Public", "National Holiday"])
        writer.writerow(["2026-10-02", "Gandhi Jayanti", "Public", "National Holiday"])
        res = HttpResponse(buf.getvalue(), content_type="text/csv; charset=utf-8")
        res["Content-Disposition"] = 'attachment; filename="holidays_sample.csv"'
        return res

    @action(detail=False, methods=["post"], url_path="import-csv")
    def import_csv(self, request):
        csv_text = None
        if "file" in request.FILES:
            raw_file = request.FILES["file"]
            csv_text = raw_file.read().decode("utf-8-sig", errors="replace")
        elif isinstance(request.data, dict) and request.data.get("csv_text"):
            csv_text = str(request.data["csv_text"])

        if not csv_text or not csv_text.strip():
            return Response(
                {"detail": "Upload a valid CSV file (columns: date, name, holiday_type, description)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        reader = csv.DictReader(io.StringIO(csv_text))
        created_count = 0
        updated_count = 0
        errors = []
        valid_types = {c[0] for c in Holiday.TYPE_CHOICES}

        def _parse_any_date(val: str):
            s = (val or "").strip()
            if not s:
                return None
            d = parse_date(s)
            if d:
                return d
            for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
                try:
                    return dt.datetime.strptime(s, fmt).date()
                except ValueError:
                    continue
            return None

        with transaction.atomic():
            for idx, row in enumerate(reader, start=2):
                norm = {str(k or "").strip().lower(): str(v or "").strip() for k, v in row.items()}
                date_val = _parse_any_date(norm.get("date", ""))
                name_val = norm.get("name", "")
                if not date_val or not name_val:
                    errors.append(f"Row {idx}: valid 'date' (YYYY-MM-DD or DD-MM-YYYY) and 'name' are required.")
                    continue
                h_type = norm.get("holiday_type") or norm.get("type") or "Public"
                if h_type not in valid_types:
                    h_type = "Public"
                desc = norm.get("description", "")
                _, was_created = Holiday.objects.update_or_create(
                    date=date_val,
                    branch=None,
                    defaults={"name": name_val[:150], "holiday_type": h_type, "description": desc, "is_active": True},
                )
                if was_created:
                    created_count += 1
                else:
                    updated_count += 1

        return Response(
            {
                "success": True,
                "created": created_count,
                "updated": updated_count,
                "errors": errors,
            },
            status=status.HTTP_200_OK,
        )


class HRPolicyView(APIView):
    """
    Retrieves and updates HR/Payroll/Attendance/Travel policies stored in SystemSetting('hr').
    GET is available to HR/Attendance/Payroll/Travel/Settings viewers; PUT/PATCH requires Edit access.
    """

    permission_classes = [IsAuthenticated, HasERPModulePermission]
    erp_modules = ["Payroll", "Attendance", "Employees", "Travel", "Settings"]

    def get(self, request):
        return Response(get_hr_policy_data(), status=status.HTTP_200_OK)

    def put(self, request):
        payload = request.data.get("data", request.data) if isinstance(request.data, dict) else {}
        if not isinstance(payload, dict):
            return Response({"detail": "Expected JSON object."}, status=status.HTTP_400_BAD_REQUEST)
        merged = {**get_hr_policy_data(), **payload}
        setting, _ = SystemSetting.objects.update_or_create(
            section="hr",
            defaults={"data": merged},
        )
        splits = merged.get("role_salary_splits")
        if isinstance(splits, dict):
            for title_key, cfg in splits.items():
                if isinstance(cfg, dict):
                    desig = Designation.objects.filter(title__iexact=str(title_key).strip()).first()
                    if desig:
                        desig.default_base_salary = Decimal(str(cfg.get("base_salary", 0) or 0))
                        desig.default_role_allowance = Decimal(str(cfg.get("role_allowance", 0) or 0))
                        desig.save(update_fields=["default_base_salary", "default_role_allowance", "updated_at"])
        return Response(setting.data, status=status.HTTP_200_OK)

    def patch(self, request):
        return self.put(request)

