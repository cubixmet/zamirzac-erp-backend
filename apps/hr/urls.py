"""URL routes for HR and Payroll application."""

from rest_framework.routers import DefaultRouter

from apps.hr.views import (
    AttendanceAppealViewSet,
    AttendanceRecordViewSet,
    DepartmentViewSet,
    DesignationViewSet,
    EmployeeViewSet,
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
router.register(r"leave-types", LeaveTypeViewSet, basename="leave-type")
router.register(r"leaves", LeaveRequestViewSet, basename="leave")
router.register(r"payroll-runs", PayrollRunViewSet, basename="payroll-run")
router.register(r"payroll-slips", PayrollSlipViewSet, basename="payroll-slip")
router.register(r"salary-revisions", SalaryRevisionViewSet, basename="salary-revision")
router.register(r"travel-claims", TravelClaimViewSet, basename="travel-claim")

urlpatterns = router.urls
