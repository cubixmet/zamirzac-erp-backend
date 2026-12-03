"""
API views for Human Resources, Payroll, Attendance, Leaves, and Travel.
Conforms strictly to frontend contracts in src/data/hr.ts and ERP RBAC matrix.
"""

from decimal import Decimal
from django.db import connection, transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date
from typing import Any, cast
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

import hashlib
import secrets
import string
from apps.common.exports import TabularExportMixin, build_document_pdf_response, fmt_inr_pdf
from apps.common.permissions import HasERPModulePermission
from apps.common.utils import haversine_distance_meters
from apps.core.models import Branch, Role, User, UserManager
from apps.hr.services.email_notifications import send_employee_welcome_email
from apps.hr.models import (
    AttendanceAppeal,
    AttendanceRecord,
    Department,
    Designation,
    Employee,
    LeaveRequest,
    LeaveType,
    PayrollRun,
    PayrollSlip,
    TravelClaim,
)
from apps.hr.serializers import (
    AttendanceAppealSerializer,
    AttendancePunchSerializer,
    AttendanceRecordSerializer,
    DepartmentSerializer,
    DesignationSerializer,
    EmployeeSerializer,
    LeaveRequestSerializer,
    LeaveTypeSerializer,
    PayrollRunSerializer,
    PayrollSlipSerializer,
    TravelClaimSerializer,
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
            frontend_url="http://localhost:8080",
            request_user=request.user if hasattr(request, "user") else None,
        )

        if not email_result.get("success"):
            err_msg = email_result.get("error") or "Welcome credentials email delivery failed via SMTP."
            transaction.set_rollback(True)
            return Response(
                {"detail": f"Email delivery failed: {err_msg}. Employee was not created."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def perform_update(self, serializer):
        employee = serializer.save()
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
            frontend_url="http://localhost:8080",
            request_user=request.user,
        )
        return Response(
            {
                "success": True,
                "message": f"Welcome credentials email sent to {email}.",
                "recipient": email,
                "password": raw_password,
                "details": res,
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

    @action(detail=False, methods=["get"], url_path="today")
    def today(self, request):
        """
        Returns today's attendance status, active branch geofence, and employee details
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

        today_date = timezone.localdate()
        record = None
        if employee:
            record = AttendanceRecord.objects.filter(employee=employee, date=today_date).first()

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
                "server_time": timezone.localtime().strftime("%H:%M:%S"),
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=["post"], url_path="punch")
    def punch(self, request):
        """
        Records daily mobile/web employee attendance punch validated against
        the branch physical geofence (150m radius).
        """
        serializer = AttendancePunchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = cast(dict[str, Any], serializer.validated_data)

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

        with transaction.atomic():
            record = (
                AttendanceRecord.objects.select_for_update()
                .filter(employee=employee, date=today)
                .first()
            )

            if not record:
                # Check-in
                status_val = "Late" if now_time_str > "09:30" else "Present"
                loc_label = f"{branch.name} (Verified GPS)" if dist is not None else branch.name
                record = AttendanceRecord.objects.create(
                    employee=employee,
                    date=today,
                    status=status_val,
                    check_in=now_time_str,
                    check_out="—",
                    location=loc_label,
                    latitude=data.get("latitude"),
                    longitude=data.get("longitude"),
                    accuracy_meters=data.get("accuracy"),
                )
                if selfie_file:
                    record.selfie.save(selfie_file.name or f"selfie_{record.pk}.jpg", selfie_file, save=True)
                action_taken = "Check-in"
            else:
                # Check-out or update check-out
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
                if selfie_file:
                    record.selfie.save(selfie_file.name or f"selfie_{record.pk}.jpg", selfie_file, save=False)
                record.save(update_fields=["check_out", "hours_worked", "location", "latitude", "longitude", "accuracy_meters", "selfie", "updated_at"])
                action_taken = "Check-out"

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

    queryset = PayrollRun.objects.prefetch_related("slips").all()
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
        instance = self.get_object()
        flow = ["Draft", "Review", "Approved", "Processed"]
        try:
            curr_idx = flow.index(instance.status)
        except ValueError:
            curr_idx = 0

        if curr_idx < len(flow) - 1:
            next_status = flow[curr_idx + 1]
            instance.status = next_status
            if next_status == "Processed":
                instance.processed_date = timezone.now().date()
                instance.processed_by = request.user.name or request.user.email
                instance.save(update_fields=["status", "processed_date", "processed_by", "updated_at"])
            else:
                instance.save(update_fields=["status", "updated_at"])
        return Response(self.get_serializer(instance).data, status=status.HTTP_200_OK)

    @action(detail=False, methods=["post"], url_path="generate_monthly")
    def generate_monthly(self, request):
        """
        Generate or recalculate monthly payroll slips for all active employees.
        Calculates working days, LOP deductions from AttendanceRecord (Absent, Half Day)
        and approved LeaveRequest (LOP leave days), applies Kerala statutory deductions (PF, ESI, PT, TDS),
        and updates PayrollRun in an atomic database transaction.
        """
        month_str = request.data.get("month") or timezone.now().strftime("%B %Y")
        
        month_names = {
            "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
            "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
            "august": 8, "aug": 8, "september": 9, "sep": 9, "october": 10, "oct": 10,
            "november": 11, "nov": 11, "december": 12, "dec": 12
        }
        parts = month_str.lower().split()
        year = timezone.now().year
        month_num = timezone.now().month
        for p in parts:
            if p.isdigit() and len(p) == 4:
                year = int(p)
            elif p in month_names:
                month_num = month_names[p]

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
            total_gross = Decimal("0.00")
            total_deductions = Decimal("0.00")
            total_net = Decimal("0.00")

            for emp in active_emps:
                basic = float(emp.basic_salary or 0)
                hra = float(emp.hra or 0)
                conveyance = float(emp.conveyance or 0)
                special = float(emp.special_allowance or 0)
                gross = float(emp.gross_salary or (basic + hra + conveyance + special))
                if gross <= 0 and (basic + hra + conveyance + special) > 0:
                    gross = basic + hra + conveyance + special

                # Attendance records for month
                att_qs = AttendanceRecord.objects.filter(
                    employee=emp,
                    date__year=year,
                    date__month=month_num
                )
                absent_days = att_qs.filter(status="Absent").count()
                half_days = att_qs.filter(status="Half Day").count()
                att_lop = float(absent_days) + (float(half_days) * 0.5)

                # Approved LOP leaves for month
                leave_qs = LeaveRequest.objects.filter(
                    employee=emp,
                    status="Approved",
                    leave_type__in=["LOP", "Unpaid"],
                    from_date__year=year,
                    from_date__month=month_num
                )
                leave_lop = sum(float(leave_req.days) for leave_req in leave_qs)

                total_lop = min(30.0, att_lop + leave_lop)
                paid_days = max(0.0, 30.0 - total_lop)

                # Pro-rated earnings based on paid days
                rate_ratio = paid_days / 30.0
                earned_basic = round(basic * rate_ratio, 2)
                earned_hra = round(hra * rate_ratio, 2)
                earned_conveyance = round(conveyance * rate_ratio, 2)
                earned_special = round(special * rate_ratio, 2)
                lop_deduction = round(gross * (total_lop / 30.0), 2)
                earned_gross = round(gross - lop_deduction, 2)

                # Statutory deductions
                pf = round(min(earned_basic, 15000.0) * 0.12, 2) if earned_basic > 0 else 0.0
                esi = round(earned_gross * 0.0075, 2) if (earned_gross > 0 and gross <= 21000.0) else 0.0
                pt = 208.0 if (gross > 20000.0 and earned_gross > 10000.0) else 0.0
                tds = round((earned_gross - 62500.0) * 0.1, 2) if earned_gross > 62500.0 else 0.0
                emp_deductions = round(pf + esi + pt + tds, 2)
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
                    "basic": Decimal(str(earned_basic)),
                    "hra": Decimal(str(earned_hra)),
                    "conveyance": Decimal(str(earned_conveyance)),
                    "special": Decimal(str(earned_special)),
                    "overtime": Decimal("0.00"),
                    "ta": Decimal("0.00"),
                    "adjust": Decimal("0.00"),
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
    action_permissions_map = {"pdf": "View"}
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
        emp = s.employee
        party_lines = [emp.name] if emp else ["-"]
        if emp:
            party_lines.append(f"Employee ID: {emp.code}")
            dept = emp.department.name if emp.department else ""
            desig = emp.designation.title if emp.designation else ""
            if dept or desig:
                party_lines.append(" · ".join(p for p in [dept, desig] if p))
        earnings_deductions = [
            ["Basic Salary", fmt_inr_pdf(s.basic), "Provident Fund (PF)", fmt_inr_pdf(s.pf)],
            ["House Rent Allowance (HRA)", fmt_inr_pdf(s.hra), "ESI", fmt_inr_pdf(s.esi)],
            ["Conveyance", fmt_inr_pdf(s.conveyance), "Professional Tax (PT)", fmt_inr_pdf(s.pt)],
            ["Special Allowance", fmt_inr_pdf(s.special), "Income Tax (TDS)", fmt_inr_pdf(s.tds)],
            ["Overtime & Travel Allowance", fmt_inr_pdf((s.overtime or 0) + (s.ta or 0)), "Salary Advance", fmt_inr_pdf(s.advance)],
        ]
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
                ("LOP Days", str(s.lop_days)),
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
        )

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
            instance = TravelClaim.objects.select_for_update().select_related("employee").get(pk=instance.pk)
            instance.status = "Approved"
            instance.save(update_fields=["status", "updated_at"])

            # Auto-credit approved allowance to employee's monthly PayrollSlip
            month_str = instance.claim_date.strftime("%b %Y")
            slip = PayrollSlip.objects.select_for_update().filter(employee=instance.employee, month__icontains=month_str).first()
            if slip:
                total_ta = TravelClaim.objects.filter(
                    employee=instance.employee,
                    claim_date__year=instance.claim_date.year,
                    claim_date__month=instance.claim_date.month,
                    status__in=["Approved", "Paid"],
                ).aggregate(total=Sum("allowance"))["total"] or Decimal("0.00")
                slip.ta = total_ta
                slip.gross = (
                    slip.basic + slip.hra + slip.conveyance + slip.special + slip.overtime + slip.ta + slip.adjust
                )
                slip.net = slip.gross - slip.deductions
                slip.save(update_fields=["ta", "gross", "net", "updated_at"])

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

