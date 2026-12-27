"""
Human Resources and Payroll Models for Zamirzac Solutions ERP.
Covers Departments, Designations, Employees, Attendance, Leaves, Payroll Runs/Slips, and Travel Claims.
Conforms strictly to frontend contracts in src/data/hr.ts and AI_DEVELOPMENT_RULES.md.
"""

from decimal import Decimal
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from apps.common.models import BaseERPModel


class Department(BaseERPModel):
    """Departments (e.g. Production, Sales & Marketing, Accounts & Finance)."""

    code = models.CharField(max_length=20, unique=True, db_index=True)
    name = models.CharField(max_length=100)
    head = models.CharField(max_length=100, blank=True)
    location = models.CharField(max_length=100, blank=True)
    budget = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        ordering = ["code"]
        verbose_name = "Department"
        verbose_name_plural = "Departments"

    def __str__(self):
        return f"{self.code} - {self.name}"


class Designation(BaseERPModel):
    """Job designations and salary pay-bands."""

    code = models.CharField(max_length=20, unique=True, db_index=True)
    title = models.CharField(max_length=100)
    department = models.ForeignKey(
        Department, on_delete=models.SET_NULL, null=True, blank=True, related_name="designations"
    )
    grade = models.CharField(max_length=20, blank=True)
    min_salary = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    max_salary = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    default_base_salary = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    default_role_allowance = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        ordering = ["code"]
        verbose_name = "Designation"
        verbose_name_plural = "Designations"

    def __str__(self):
        return f"{self.title} ({self.grade})"


class Employee(BaseERPModel):
    """Employee master records with salary structure, contact info, and status."""

    GENDER_CHOICES = [
        ("Male", "Male"),
        ("Female", "Female"),
        ("Other", "Other"),
    ]
    STATUS_CHOICES = [
        ("Active", "Active"),
        ("On Leave", "On Leave"),
        ("Probation", "Probation"),
        ("Resigned", "Resigned"),
    ]
    TYPE_CHOICES = [
        ("Full-time", "Full-time"),
        ("Contract", "Contract"),
    ]
    VEHICLE_CHOICES = [
        ("Own Vehicle", "Own Vehicle"),
        ("Company Vehicle", "Company Vehicle"),
        ("None", "None"),
    ]

    code = models.CharField(max_length=20, unique=True, db_index=True)
    name = models.CharField(max_length=150)
    gender = models.CharField(max_length=20, choices=GENDER_CHOICES, default="Male")
    department = models.ForeignKey(
        Department, on_delete=models.SET_NULL, null=True, blank=True, related_name="employees"
    )
    designation = models.ForeignKey(
        Designation, on_delete=models.SET_NULL, null=True, blank=True, related_name="employees"
    )
    phone = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    joined_date = models.DateField(default=timezone.localdate)
    dob = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="Active", db_index=True)
    city = models.CharField(max_length=100, blank=True)
    address = models.TextField(blank=True)
    blood_group = models.CharField(max_length=10, blank=True)
    pan = models.CharField(max_length=20, blank=True)
    uan = models.CharField(max_length=30, blank=True)
    bank_name = models.CharField(max_length=100, blank=True)
    account_number = models.CharField(max_length=50, blank=True)

    basic_salary = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    role_allowance = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    hra = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    conveyance = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    special_allowance = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    gross_salary = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    pf_applicable = models.BooleanField(default=True, help_text="Whether 12% Provident Fund deduction applies")
    esi_applicable = models.BooleanField(default=True, help_text="Whether 0.75% ESI deduction applies when eligible")

    manager_name = models.CharField(max_length=150, blank=True)
    employment_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default="Full-time")
    vehicle_type = models.CharField(max_length=30, choices=VEHICLE_CHOICES, default="None")

    # Shift schedule — stored as "HH:MM" strings (e.g. "09:30", "18:00").
    # Default mirrors the original hardcoded frontend values so existing employees
    # continue to work correctly after migration.
    shift_start = models.CharField(max_length=5, blank=True, default="09:30")
    shift_end = models.CharField(max_length=5, blank=True, default="18:00")

    class Meta:
        ordering = ["code"]
        verbose_name = "Employee"
        verbose_name_plural = "Employees"

    def __str__(self):
        return f"{self.code} - {self.name}"

    @property
    def initials(self):
        words = self.name.split()
        return "".join(w[0] for w in words[:2]).upper() if words else "EM"


class AttendanceRecord(BaseERPModel):
    """Daily check-in/out records per employee."""

    STATUS_CHOICES = [
        ("Present", "Present"),
        ("Absent", "Absent"),
        ("Late", "Late"),
        ("Half Day", "Half Day"),
        ("Leave", "Leave"),
    ]

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="attendance_records")
    date = models.DateField(db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="Present", db_index=True)
    check_in = models.CharField(max_length=20, blank=True)
    check_out = models.CharField(max_length=20, blank=True)
    auto_clocked_out = models.BooleanField(default=False)
    ot_check_in = models.CharField(max_length=20, blank=True)
    ot_check_out = models.CharField(max_length=20, blank=True)
    ot_hours = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    late_minutes = models.PositiveIntegerField(default=0)
    hours_worked = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    location = models.CharField(max_length=150, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    accuracy_meters = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    selfie = models.FileField(upload_to="attendance/selfies/%Y/%m/", null=True, blank=True)
    check_out_selfie = models.FileField(upload_to="attendance/selfies/%Y/%m/", null=True, blank=True)

    class Meta:
        ordering = ["-date", "employee"]
        unique_together = ("employee", "date")
        verbose_name = "Attendance Record"
        verbose_name_plural = "Attendance Records"

    def __str__(self):
        return f"{self.employee.code} ({self.date}): {self.status}"


class AttendanceAppeal(BaseERPModel):
    """Attendance submission outside geofence boundary requesting supervisor review."""

    STATUS_CHOICES = [
        ("Pending", "Pending"),
        ("Approved", "Approved"),
        ("Rejected", "Rejected"),
    ]
    TYPE_CHOICES = [
        ("Check-in", "Check-in"),
        ("Check-out", "Check-out"),
    ]

    code = models.CharField(max_length=30, unique=True, db_index=True)
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="attendance_appeals")
    branch = models.ForeignKey(
        "core.Branch", on_delete=models.SET_NULL, null=True, blank=True, related_name="attendance_appeals"
    )
    date = models.DateField(default=timezone.localdate, db_index=True)
    time = models.CharField(max_length=20, blank=True)
    punch_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default="Check-in")
    place = models.CharField(max_length=255, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    distance_meters = models.PositiveIntegerField(default=0)
    reason = models.CharField(max_length=100, blank=True)
    message = models.TextField(blank=True)
    selfie = models.FileField(upload_to="attendance/appeals/%Y/%m/", null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="Pending", db_index=True)
    reviewer = models.CharField(max_length=150, blank=True)
    review_note = models.TextField(blank=True)

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "Attendance Appeal"
        verbose_name_plural = "Attendance Appeals"

    def __str__(self):
        return f"{self.code} - {self.employee.name} ({self.status})"


class LeaveType(BaseERPModel):
    """Leave entitlements, allowance days per year, and carry forward policies."""

    code = models.CharField(max_length=20, unique=True, db_index=True)
    name = models.CharField(max_length=100)
    days_per_year = models.PositiveIntegerField(default=12)
    is_paid = models.BooleanField(default=True)
    carry_forward = models.BooleanField(default=False)
    color = models.CharField(max_length=30, default="#3b82f6")
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["code"]
        verbose_name = "Leave Type"
        verbose_name_plural = "Leave Types"

    def __str__(self):
        return f"{self.code} - {self.name}"


class LeaveRequest(BaseERPModel):
    """Leave applications and approval statuses."""

    TYPE_CHOICES = [
        ("CL", "Casual Leave"),
        ("SL", "Sick Leave"),
        ("EL", "Earned Leave"),
        ("ML", "Maternity Leave"),
        ("LOP", "Loss of Pay"),
        ("CO", "Compensatory Off"),
    ]
    STATUS_CHOICES = [
        ("Requested", "Requested"),
        ("Approved", "Approved"),
        ("Rejected", "Rejected"),
        ("Completed", "Completed"),
    ]

    code = models.CharField(max_length=30, unique=True, db_index=True)
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="leave_requests")
    leave_type = models.CharField(max_length=10, choices=TYPE_CHOICES, default="CL")
    from_date = models.DateField()
    to_date = models.DateField()
    days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal("1.0"))
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="Requested", db_index=True)
    applied_date = models.DateField(default=timezone.localdate)
    approver_name = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ["-from_date"]
        verbose_name = "Leave Request"
        verbose_name_plural = "Leave Requests"

    def __str__(self):
        return f"{self.code} - {self.employee.name} ({self.leave_type})"


class PayrollRun(BaseERPModel):
    """Monthly payroll batch summary."""

    STATUS_CHOICES = [
        ("Draft", "Draft"),
        ("Review", "Review"),
        ("Approved", "Approved"),
        ("Processed", "Processed"),
    ]

    code = models.CharField(max_length=30, unique=True, db_index=True)
    month = models.CharField(max_length=30, db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="Draft")
    total_employees = models.PositiveIntegerField(default=0)
    gross_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    deductions_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    net_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    processed_date = models.DateField(null=True, blank=True)
    processed_by = models.CharField(max_length=150, blank=True)
    payment_account = models.ForeignKey(
        "finance.Account",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payroll_runs",
        help_text="Bank or Cash GL account used to disburse net payroll",
    )
    journal_entry = models.ForeignKey(
        "finance.JournalEntry",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payroll_runs",
        help_text="Auto-posted payroll voucher upon processing",
    )

    class Meta:
        ordering = ["-id"]
        verbose_name = "Payroll Run"
        verbose_name_plural = "Payroll Runs"

    def __str__(self):
        return f"{self.code} - {self.month} ({self.status})"


class PayrollSlip(BaseERPModel):
    """Detailed employee monthly payslip with earnings and statutory deductions."""

    code = models.CharField(max_length=50, unique=True, db_index=True)
    payroll_run = models.ForeignKey(
        PayrollRun, on_delete=models.CASCADE, related_name="slips", null=True, blank=True
    )
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="payroll_slips")
    month = models.CharField(max_length=30, db_index=True)
    working_days = models.PositiveIntegerField(default=30)
    lop_days = models.PositiveIntegerField(default=0)

    basic = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    role_allowance = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    hra = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    conveyance = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    special = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    overtime = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    ta = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    reimbursement = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Approved employee company-expense claims reimbursed in this payslip",
    )
    adjust = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    late_minutes = models.PositiveIntegerField(default=0)
    late_deduction = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    sandwich_lop_days = models.DecimalField(max_digits=5, decimal_places=1, default=Decimal("0.0"))
    pf = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    esi = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    pt = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    tds = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    advance = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    gross = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    deductions = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    net = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        ordering = ["-month", "employee"]
        verbose_name = "Payroll Slip"
        verbose_name_plural = "Payroll Slips"

    def __str__(self):
        return f"{self.code} - {self.employee.name} ({self.month})"


class TravelClaim(BaseERPModel):
    """Field travel claims and fuel / mileage allowances."""

    STATUS_CHOICES = [
        ("In progress", "In progress"),
        ("Submitted", "Submitted"),
        ("Approved", "Approved"),
        ("Rejected", "Rejected"),
        ("Paid", "Paid"),
    ]

    code = models.CharField(max_length=30, unique=True, db_index=True)
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="travel_claims")
    claim_date = models.DateField(default=timezone.localdate)
    from_location = models.CharField(max_length=150)
    to_location = models.CharField(max_length=150)
    via_locations = models.CharField(max_length=255, blank=True)
    start_time = models.CharField(max_length=20, blank=True)
    end_time = models.CharField(max_length=20, blank=True)
    start_latitude = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    start_longitude = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    end_latitude = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    end_longitude = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    route_geometry = models.JSONField(null=True, blank=True, help_text="GeoJSON coordinates array for road polyline")
    receipt_url = models.CharField(max_length=500, blank=True, help_text="Receipt or fuel bill attachment URL")
    km = models.DecimalField(max_digits=8, decimal_places=1, default=Decimal("0.0"))
    gps_km = models.DecimalField(max_digits=8, decimal_places=1, default=Decimal("0.0"))
    rate_per_km = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal("0.00"))
    allowance = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    purpose = models.CharField(max_length=200, blank=True)
    customer = models.CharField(max_length=150, blank=True)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="Submitted", db_index=True)
    vehicle = models.CharField(max_length=50, blank=True)

    class Meta:
        ordering = ["-claim_date"]
        verbose_name = "Travel Claim"
        verbose_name_plural = "Travel Claims"

    def __str__(self):
        return f"{self.code} - {self.employee.name} (₹{self.allowance})"


class SalaryRevision(BaseERPModel):
    """Historical audit trail of employee salary revisions, increments, and adjustments."""

    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name="salary_revisions"
    )
    effective_date = models.DateField(default=timezone.localdate, db_index=True)
    change_type = models.CharField(max_length=60, default="Salary revision")
    previous_gross = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    new_gross = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    reason = models.CharField(max_length=255, blank=True)
    approved_by = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ["-effective_date", "-id"]
        verbose_name = "Salary Revision"
        verbose_name_plural = "Salary Revisions"

    def __str__(self):
        return f"{self.employee.code}: {self.previous_gross} -> {self.new_gross}"


class Holiday(BaseERPModel):
    """Company, public, and weekly holidays used for attendance calendar & sandwich-leave payroll."""

    TYPE_CHOICES = [
        ("Public", "Public"),
        ("Company", "Company"),
        ("Optional", "Optional"),
        ("Weekly Off", "Weekly Off"),
    ]

    date = models.DateField(db_index=True)
    name = models.CharField(max_length=150)
    holiday_type = models.CharField(max_length=30, choices=TYPE_CHOICES, default="Public")
    branch = models.ForeignKey(
        "core.Branch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="holidays",
        help_text="Null means holiday applies to all branches",
    )
    description = models.TextField(blank=True)

    class Meta:
        ordering = ["date", "id"]
        verbose_name = "Holiday"
        verbose_name_plural = "Holidays"
        unique_together = ("date", "branch")

    def __str__(self):
        return f"{self.date} - {self.name}"


class ExpenseClaim(BaseERPModel):
    """
    Company expense claims paid out-of-pocket by an employee (e.g., staff tea/snacks,
    local delivery/auto charges, stationery, urgent petty bills) for approval and
    reimbursement through monthly payroll.
    """

    CATEGORY_CHOICES = [
        ("Tea & Refreshments", "Tea & Refreshments"),
        ("Local Conveyance", "Local Conveyance"),
        ("Courier & Delivery", "Courier & Delivery"),
        ("Office Supplies", "Office Supplies"),
        ("Repairs & Maintenance", "Repairs & Maintenance"),
        ("Client Hospitality", "Client Hospitality"),
        ("Other", "Other"),
    ]

    STATUS_CHOICES = [
        ("Submitted", "Submitted"),
        ("Approved", "Approved"),
        ("Voucher Issued", "Voucher Issued"),
        ("Rejected", "Rejected"),
        ("Paid", "Paid"),
    ]

    SETTLEMENT_MODES = [
        ("Salary Payroll", "Salary Payroll"),
        ("Instant Voucher", "Instant Voucher"),
    ]

    code = models.CharField(max_length=30, unique=True, db_index=True)
    employee = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name="expense_claims"
    )
    expense_date = models.DateField(default=timezone.localdate, db_index=True)
    expense_time = models.CharField(max_length=20, blank=True)
    category = models.CharField(
        max_length=50, choices=CATEGORY_CHOICES, default="Tea & Refreshments"
    )
    title = models.CharField(
        max_length=200, help_text="What was purchased / paid for (e.g. Tea for staff)"
    )
    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    receipt = models.FileField(
        upload_to="expense_receipts/%Y/%m/", null=True, blank=True
    )
    notes = models.TextField(blank=True)
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="Submitted", db_index=True
    )
    settlement_mode = models.CharField(
        max_length=30, choices=SETTLEMENT_MODES, default="Salary Payroll", db_index=True
    )
    voucher_code = models.CharField(max_length=30, blank=True, db_index=True)
    approved_by = models.CharField(max_length=150, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.CharField(max_length=255, blank=True)
    payroll_run = models.ForeignKey(
        PayrollRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="expense_claims",
    )
    payment_account = models.ForeignKey(
        "finance.Account",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="expense_claim_payments",
    )
    journal_entry = models.ForeignKey(
        "finance.JournalEntry",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="expense_claims",
    )
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-expense_date", "-id"]
        verbose_name = "Expense Claim"
        verbose_name_plural = "Expense Claims"

    def __str__(self):
        return f"{self.code} - {self.employee.name} (₹{self.amount})"
