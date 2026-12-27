"""URL routes for HR and Payroll application."""

from django.urls import path
from rest_framework.routers import DefaultRouter

from apps.hr.views import (
    AttendanceAppealViewSet,
    AttendanceRecordViewSet,
    DepartmentViewSet,
    DesignationViewSet,
    EmployeeViewSet,
    ExpenseClaimViewSet,
    HolidayViewSet,
    HRPolicyView,
    LeaveRequestViewSet,
    LeaveTypeViewSet,
    PayrollRunViewSet,
    PayrollSlipViewSet,
    SalaryRevisionViewSet,
    TravelClaimViewSet,
)

router = DefaultRouter()
router.register(r"departments", DepartmentViewSet, basename="department")
router.register(r"designations", DesignationViewSet, basename="designation")
router.register(r"employees", EmployeeViewSet, basename="employee")
router.register(r"attendance", AttendanceRecordViewSet, basename="attendance")
router.register(r"appeals", AttendanceAppealViewSet, basename="appeal")
router.register(r"holidays", HolidayViewSet, basename="holiday")
router.register(r"leave-types", LeaveTypeViewSet, basename="leave-type")
router.register(r"leaves", LeaveRequestViewSet, basename="leave")
router.register(r"payroll-runs", PayrollRunViewSet, basename="payroll-run")
router.register(r"payroll-slips", PayrollSlipViewSet, basename="payroll-slip")
router.register(r"salary-revisions", SalaryRevisionViewSet, basename="salary-revision")
router.register(r"travel-claims", TravelClaimViewSet, basename="travel-claim")
router.register(r"expense-claims", ExpenseClaimViewSet, basename="expense-claim")

urlpatterns = [
    path("policy/", HRPolicyView.as_view(), name="hr-policy"),
    *router.urls,
]
