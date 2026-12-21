"""
Django Admin configuration for HR & Payroll models.
"""

import secrets
import string
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import transaction
from apps.core.models import Role, User
from apps.hr.services.email_notifications import send_employee_welcome_email
from apps.hr.models import (
    AttendanceAppeal,
    AttendanceRecord,
    Department,
    Designation,
    Employee,
    ExpenseClaim,
    LeaveRequest,
    LeaveType,
    PayrollRun,
    PayrollSlip,
    SalaryRevision,
    TravelClaim,
)


@admin.register(LeaveType)
class LeaveTypeAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "days_per_year", "is_paid", "carry_forward", "is_active")
    list_filter = ("is_active", "is_paid", "carry_forward")
    search_fields = ("code", "name")


@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "head", "location", "budget", "is_active", "created_at")
    list_filter = ("is_active", "location")
    search_fields = ("code", "name", "head", "location")


@admin.register(Designation)
class DesignationAdmin(admin.ModelAdmin):
    list_display = ("code", "title", "department", "grade", "min_salary", "max_salary", "is_active")
    list_filter = ("is_active", "department", "grade")
    search_fields = ("code", "title")


@admin.register(Employee)
class EmployeeAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "name",
        "department",
        "designation",
        "phone",
        "email",
        "status",
        "joined_date",
        "gross_salary",
        "is_active",
    )
    list_filter = ("status", "is_active", "department", "gender", "employment_type")
    search_fields = ("code", "name", "phone", "email", "pan", "uan")
    ordering = ("code",)

    def save_model(self, request, obj, form, change):
        if not change:  # Creating new employee
            email = (obj.email or "").strip().lower()
            if not email or "@" not in email:
                raise ValidationError("Valid employee email is required to register an employee and send login credentials.")

            with transaction.atomic():
                super().save_model(request, obj, form, change)

                alphabet = string.ascii_letters + string.digits
                raw_password = "".join(secrets.choice(alphabet) for _ in range(10)) + "#Z1"
                user = User.objects.filter(email__iexact=email).first()
                if not user:
                    default_role = Role.objects.filter(name__icontains="Staff").first() or Role.objects.first()
                    user = User.objects.create_user(
                        email=email,
                        password=raw_password,
                        name=obj.name,
                        role=default_role,
                    )
                else:
                    user.set_password(raw_password)
                    user.save(update_fields=["password"])

                email_result = send_employee_welcome_email(
                    employee=obj,
                    raw_password=raw_password,
                    frontend_url="http://localhost:8080",
                    request_user=request.user,
                )

                if not email_result.get("success"):
                    err_msg = email_result.get("error") or "Welcome credentials email delivery failed via SMTP."
                    transaction.set_rollback(True)
                    raise ValidationError(f"Email delivery failed: {err_msg}. Employee was not created.")
        else:
            super().save_model(request, obj, form, change)


@admin.register(AttendanceRecord)
class AttendanceRecordAdmin(admin.ModelAdmin):
    list_display = ("date", "employee", "status", "check_in", "check_out", "hours_worked", "location")
    list_filter = ("status", "date")
    search_fields = ("employee__name", "employee__code", "location")
    date_hierarchy = "date"


@admin.register(AttendanceAppeal)
class AttendanceAppealAdmin(admin.ModelAdmin):
    list_display = ("code", "employee", "date", "time", "punch_type", "distance_meters", "status", "reviewer")
    list_filter = ("status", "punch_type", "date")
    search_fields = ("code", "employee__name", "employee__code", "place", "reason")


@admin.register(LeaveRequest)
class LeaveRequestAdmin(admin.ModelAdmin):
    list_display = ("code", "employee", "leave_type", "from_date", "to_date", "days", "status", "approver_name")
    list_filter = ("status", "leave_type")
    search_fields = ("code", "employee__name", "employee__code", "reason")


@admin.register(PayrollRun)
class PayrollRunAdmin(admin.ModelAdmin):
    list_display = ("code", "month", "status", "total_employees", "gross_amount", "deductions_amount", "net_amount", "processed_date")
    list_filter = ("status", "month")
    search_fields = ("code", "month")


@admin.register(PayrollSlip)
class PayrollSlipAdmin(admin.ModelAdmin):
    list_display = ("code", "payroll_run", "employee", "month", "gross", "deductions", "net")
    list_filter = ("payroll_run", "month")
    search_fields = ("code", "employee__name", "employee__code")


@admin.register(TravelClaim)
class TravelClaimAdmin(admin.ModelAdmin):
    list_display = ("code", "employee", "claim_date", "from_location", "to_location", "km", "allowance", "status", "vehicle")
    list_filter = ("status", "vehicle")
    search_fields = ("code", "employee__name", "from_location", "to_location")


@admin.register(SalaryRevision)
class SalaryRevisionAdmin(admin.ModelAdmin):
    list_display = ("employee", "effective_date", "change_type", "previous_gross", "new_gross", "approved_by")
    list_filter = ("change_type", "effective_date")
    search_fields = ("employee__name", "employee__code", "reason")


@admin.register(ExpenseClaim)
class ExpenseClaimAdmin(admin.ModelAdmin):
    list_display = ("code", "employee", "expense_date", "category", "title", "amount", "status", "payroll_run")
    list_filter = ("status", "category")
    search_fields = ("code", "employee__name", "title")
