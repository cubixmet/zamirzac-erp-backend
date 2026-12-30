"""
Serializers for HR and Payroll models.
Matches frontend types in src/data/hr.ts and enforces validation.
"""

import base64
from decimal import Decimal
from django.core.files.base import ContentFile
from rest_framework import serializers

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
from apps.parties.serializers import (
    MaskedAccountNumberField,
    reject_masked_account_number,
)

MAX_SELFIE_BYTES = 5 * 1024 * 1024  # 5 MB


def validate_and_decode_selfie(raw_value, filename_prefix: str = "selfie") -> ContentFile | None:
    """Validate selfie upload size (<=5 MB) and real image magic bytes (JPEG, PNG, WebP)."""
    if raw_value is None or raw_value == "":
        return None

    if hasattr(raw_value, "read"):
        if getattr(raw_value, "size", 0) > MAX_SELFIE_BYTES:
            raise serializers.ValidationError("Selfie image exceeds maximum allowed size of 5 MB.")
        pos = raw_value.tell() if hasattr(raw_value, "tell") else None
        if hasattr(raw_value, "seek"):
            raw_value.seek(0)
        decoded = raw_value.read(MAX_SELFIE_BYTES + 1)
        if hasattr(raw_value, "seek"):
            raw_value.seek(pos if pos is not None else 0)
    elif isinstance(raw_value, str):
        text = raw_value.strip()
        if not text:
            return None
        b64_str = text
        if text.startswith("data:"):
            if "," not in text:
                raise serializers.ValidationError("Malformed base64 data URI for selfie.")
            header, b64_str = text.split(",", 1)
            header_lower = header.lower()
            if not any(m in header_lower for m in ("image/jpeg", "image/jpg", "image/png", "image/webp")):
                raise serializers.ValidationError("Unsupported selfie image type. Allowed formats: JPEG, PNG, WebP.")
        try:
            decoded = base64.b64decode("".join(b64_str.split()), validate=True)
        except Exception as exc:
            raise serializers.ValidationError("Invalid base64 selfie image data.") from exc
    else:
        raise serializers.ValidationError("Invalid selfie upload payload.")

    if not decoded:
        raise serializers.ValidationError("Selfie image cannot be empty.")
    if len(decoded) > MAX_SELFIE_BYTES:
        raise serializers.ValidationError("Selfie image exceeds maximum allowed size of 5 MB.")

    if decoded.startswith(b"\xff\xd8\xff"):
        detected_ext = "jpg"
    elif decoded.startswith(b"\x89PNG\r\n\x1a\n"):
        detected_ext = "png"
    elif len(decoded) >= 12 and decoded[:4] == b"RIFF" and decoded[8:12] == b"WEBP":
        detected_ext = "webp"
    else:
        raise serializers.ValidationError(
            "Invalid selfie file content. Only genuine JPEG, PNG, and WebP images are allowed."
        )

    return ContentFile(decoded, name=f"{filename_prefix}.{detected_ext}")


def get_hr_policy_data() -> dict:
    """Return merged HR/Payroll/Attendance/Travel settings from SystemSetting('hr')."""
    from apps.core.models import SystemSetting
    from apps.core.views import get_default_setting_data

    defaults = get_default_setting_data("hr")
    setting = SystemSetting.objects.filter(section="hr").first()
    if setting and isinstance(setting.data, dict):
        return {**defaults, **setting.data}
    return defaults


def compute_role_salary_split(
    gross: Decimal,
    designation: Designation | None = None,
    hr_policy: dict | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    """
    Splits gross salary into (basic_salary, role_allowance, resolved_gross)
    using configured role/designation split rules when available.
    """
    policy = hr_policy if hr_policy is not None else get_hr_policy_data()
    splits = policy.get("role_salary_splits") or {}
    base_cfg = Decimal("0.00")
    role_cfg = Decimal("0.00")

    if designation is not None:
        title_key = (designation.title or "").strip().lower()
        for k, v in splits.items():
            if str(k).strip().lower() == title_key and isinstance(v, dict):
                base_cfg = Decimal(str(v.get("base_salary", 0) or 0))
                role_cfg = Decimal(str(v.get("role_allowance", 0) or 0))
                break
        if base_cfg == Decimal("0.00") and role_cfg == Decimal("0.00"):
            base_cfg = Decimal(str(designation.default_base_salary or 0))
            role_cfg = Decimal(str(designation.default_role_allowance or 0))

    gross = Decimal(str(gross or 0)).quantize(Decimal("0.01"))
    if base_cfg > Decimal("0.00") or role_cfg > Decimal("0.00"):
        if gross <= Decimal("0.00"):
            basic = base_cfg.quantize(Decimal("0.01"))
            role_alw = role_cfg.quantize(Decimal("0.01"))
            return basic, role_alw, (basic + role_alw).quantize(Decimal("0.01"))
        if base_cfg > Decimal("0.00"):
            basic = min(gross, base_cfg).quantize(Decimal("0.01"))
            role_alw = max(Decimal("0.00"), gross - basic).quantize(Decimal("0.01"))
            return basic, role_alw, gross
        role_alw = min(gross, role_cfg).quantize(Decimal("0.01"))
        basic = max(Decimal("0.00"), gross - role_alw).quantize(Decimal("0.01"))
        return basic, role_alw, gross

    if gross > Decimal("0.00"):
        basic = (gross * Decimal("0.50")).quantize(Decimal("0.01"))
        return basic, Decimal("0.00"), gross
    return Decimal("0.00"), Decimal("0.00"), Decimal("0.00")


def compute_ctc_salary_split(
    gross: Decimal,
    hr_policy: dict | None = None,
    role_allowance: Decimal = Decimal("0.00"),
) -> dict[str, Decimal]:
    """
    Splits monthly Gross/CTC using configured India CTC percentages
    (Basic %, HRA %, Conveyance %, Special Allowance %).
    """
    policy = hr_policy if hr_policy is not None else get_hr_policy_data()
    basic_pct = Decimal(str(policy.get("ctc_basic_pct") or "50.00"))
    hra_pct = Decimal(str(policy.get("ctc_hra_pct") or "20.00"))
    conv_pct = Decimal(str(policy.get("ctc_conveyance_pct") or "10.00"))
    total_gross = Decimal(str(gross or "0.00")).quantize(Decimal("0.01"))
    role_alw = Decimal(str(role_allowance or "0.00")).quantize(Decimal("0.01"))
    distributable = max(Decimal("0.00"), total_gross - role_alw)

    basic = (distributable * basic_pct / Decimal("100.00")).quantize(Decimal("0.01"))
    hra = (distributable * hra_pct / Decimal("100.00")).quantize(Decimal("0.01"))
    conveyance = (distributable * conv_pct / Decimal("100.00")).quantize(Decimal("0.01"))
    special = max(Decimal("0.00"), (distributable - basic - hra - conveyance).quantize(Decimal("0.01")))
    return {
        "basic_salary": basic,
        "role_allowance": role_alw,
        "hra": hra,
        "conveyance": conveyance,
        "special_allowance": special,
        "gross_salary": (basic + role_alw + hra + conveyance + special).quantize(Decimal("0.01")),
    }


class HolidaySerializer(serializers.ModelSerializer):
    """Holiday calendar serializer."""

    branch_name = serializers.CharField(source="branch.name", read_only=True, default="All Branches")

    class Meta:
        model = Holiday
        fields = [
            "id",
            "uuid",
            "date",
            "name",
            "holiday_type",
            "branch",
            "branch_name",
            "description",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]


class DepartmentSerializer(serializers.ModelSerializer):
    """Department serializer."""

    class Meta:
        model = Department
        fields = [
            "id",
            "uuid",
            "code",
            "name",
            "head",
            "location",
            "budget",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]


class DesignationSerializer(serializers.ModelSerializer):
    """Job designation and salary band serializer."""

    department_name = serializers.CharField(source="department.name", read_only=True)

    class Meta:
        model = Designation
        fields = [
            "id",
            "uuid",
            "code",
            "title",
            "department",
            "department_name",
            "grade",
            "min_salary",
            "max_salary",
            "default_base_salary",
            "default_role_allowance",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]


class EmployeeSerializer(serializers.ModelSerializer):
    """Employee master serializer."""

    code = serializers.CharField(required=False, allow_blank=True)
    department_name = serializers.CharField(source="department.name", read_only=True)
    designation_title = serializers.CharField(source="designation.title", read_only=True)
    initials = serializers.CharField(read_only=True)
    account_number = serializers.CharField(
        max_length=50,
        write_only=True,
        required=False,
        allow_blank=True,
    )
    account_number_masked = MaskedAccountNumberField(
        source="account_number",
        read_only=True,
    )

    class Meta:
        model = Employee
        fields = [
            "id",
            "uuid",
            "code",
            "name",
            "initials",
            "gender",
            "department",
            "department_name",
            "designation",
            "designation_title",
            "phone",
            "email",
            "joined_date",
            "dob",
            "status",
            "city",
            "address",
            "blood_group",
            "pan",
            "uan",
            "bank_name",
            "account_number",
            "account_number_masked",
            "basic_salary",
            "role_allowance",
            "hra",
            "conveyance",
            "special_allowance",
            "gross_salary",
            "pf_applicable",
            "esi_applicable",
            "manager_name",
            "employment_type",
            "vehicle_type",
            "shift_start",
            "shift_end",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "initials", "created_at", "updated_at"]

    def validate_account_number(self, value):
        current = getattr(self.instance, "account_number", None)
        cleaned = reject_masked_account_number(value, current_value=current)
        return (cleaned or "").strip()

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        dept_val = data.get("department") or data.get("department_name")
        if dept_val and not str(dept_val).isdigit():
            dept_obj = Department.objects.filter(name__iexact=dept_val).first()
            if dept_obj:
                data["department"] = dept_obj.pk
            else:
                data.pop("department", None)
        desig_val = data.get("designation") or data.get("designation_title")
        if desig_val and not str(desig_val).isdigit():
            desig_obj = Designation.objects.filter(title__iexact=desig_val).first()
            if desig_obj:
                data["designation"] = desig_obj.pk
            else:
                data.pop("designation", None)
        return super().to_internal_value(data)

    def create(self, validated_data):
        code = validated_data.get("code")
        if not code:
            count = Employee.objects.count() + 1
            code = f"EMP-{count:02d}"
            while Employee.objects.filter(code=code).exists():
                count += 1
                code = f"EMP-{count:02d}"
            validated_data["code"] = code

        # Auto-split Basic + Role Allowance when gross is provided without explicit breakdown
        gross = Decimal(str(validated_data.get("gross_salary") or 0))
        basic = Decimal(str(validated_data.get("basic_salary") or 0))
        role_alw = Decimal(str(validated_data.get("role_allowance") or 0))
        hra = Decimal(str(validated_data.get("hra") or 0))
        conv = Decimal(str(validated_data.get("conveyance") or 0))
        spec = Decimal(str(validated_data.get("special_allowance") or 0))
        desig = validated_data.get("designation")
        if (gross > Decimal("0") and basic == Decimal("0") and role_alw == Decimal("0")) or (
            desig and gross == Decimal("0") and basic == Decimal("0") and role_alw == Decimal("0")
        ):
            calc_basic, calc_role, calc_gross = compute_role_salary_split(gross, designation=desig)
            if calc_gross > Decimal("0"):
                validated_data["basic_salary"] = calc_basic
                validated_data["role_allowance"] = calc_role
                validated_data["gross_salary"] = (calc_gross + hra + conv + spec).quantize(Decimal("0.01"))
        return super().create(validated_data)


class AttendanceRecordSerializer(serializers.ModelSerializer):
    """Daily attendance serializer."""

    employee_code = serializers.CharField(source="employee.code", read_only=True)
    employee_name = serializers.CharField(source="employee.name", read_only=True)

    class Meta:
        model = AttendanceRecord
        fields = [
            "id",
            "uuid",
            "employee",
            "employee_code",
            "employee_name",
            "date",
            "status",
            "check_in",
            "check_out",
            "auto_clocked_out",
            "ot_check_in",
            "ot_check_out",
            "ot_hours",
            "late_minutes",
            "hours_worked",
            "location",
            "latitude",
            "longitude",
            "accuracy_meters",
            "selfie",
            "check_out_selfie",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]

class AttendancePunchSerializer(serializers.Serializer):
    """Payload validator for mobile and web employee attendance punch."""

    latitude = serializers.DecimalField(max_digits=12, decimal_places=6, required=True)
    longitude = serializers.DecimalField(max_digits=12, decimal_places=6, required=True)
    accuracy = serializers.DecimalField(max_digits=8, decimal_places=2, required=False, allow_null=True)
    branch_id = serializers.IntegerField(required=False, allow_null=True)
    employee_id = serializers.IntegerField(required=False, allow_null=True)
    selfie = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    action = serializers.ChoiceField(
        choices=["auto", "ot_in", "ot_out"],
        required=False,
        default="auto",
    )

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        if "latitude" in data and data["latitude"] is not None:
            try:
                data["latitude"] = round(float(data["latitude"]), 6)
            except (ValueError, TypeError):
                pass
        if "longitude" in data and data["longitude"] is not None:
            try:
                data["longitude"] = round(float(data["longitude"]), 6)
            except (ValueError, TypeError):
                pass
        return super().to_internal_value(data)

    def validate_latitude(self, value):
        if not (-90 <= value <= 90):
            raise serializers.ValidationError("Latitude must be between -90 and +90 degrees.")
        return value

    def validate_longitude(self, value):
        if not (-180 <= value <= 180):
            raise serializers.ValidationError("Longitude must be between -180 and +180 degrees.")
        return value

    def validate_selfie(self, value):
        if not value or not str(value).strip():
            raise serializers.ValidationError("A live selfie photo is required to punch attendance.")
        validate_and_decode_selfie(value)
        return value


class AttendanceAppealSerializer(serializers.ModelSerializer):
    """Serializer for outside-geofence attendance appeals."""

    employee = serializers.PrimaryKeyRelatedField(queryset=Employee.objects.all(), required=False)
    employee_code = serializers.CharField(source="employee.code", read_only=True)
    employee_name = serializers.CharField(source="employee.name", read_only=True)
    department_name = serializers.CharField(source="employee.department.name", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        selfie_val = data.get("selfie")
        if isinstance(selfie_val, str):
            try:
                decoded_file = validate_and_decode_selfie(selfie_val, filename_prefix="appeal_selfie")
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({"selfie": exc.detail}) from exc
            if decoded_file is None:
                data.pop("selfie", None)
            else:
                data["selfie"] = decoded_file
        return super().to_internal_value(data)

    def validate_selfie(self, value):
        if value:
            validate_and_decode_selfie(value, filename_prefix="appeal_selfie")
        return value

    class Meta:
        model = AttendanceAppeal
        fields = [
            "id",
            "uuid",
            "code",
            "employee",
            "employee_code",
            "employee_name",
            "department_name",
            "branch",
            "branch_name",
            "date",
            "time",
            "punch_type",
            "place",
            "latitude",
            "longitude",
            "distance_meters",
            "reason",
            "message",
            "selfie",
            "status",
            "reviewer",
            "review_note",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "code", "created_at", "updated_at"]


class LeaveTypeSerializer(serializers.ModelSerializer):
    """Leave policy and annual entitlement serializer."""

    class Meta:
        model = LeaveType
        fields = [
            "id",
            "uuid",
            "code",
            "name",
            "days_per_year",
            "is_paid",
            "carry_forward",
            "color",
            "description",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]


class LeaveRequestSerializer(serializers.ModelSerializer):
    """Leave application serializer."""

    code = serializers.CharField(required=False, allow_blank=True)
    employee = serializers.PrimaryKeyRelatedField(
        queryset=Employee.objects.all(),
        required=False,
        allow_null=True,
    )
    employee_code = serializers.CharField(source="employee.code", read_only=True)
    employee_name = serializers.CharField(source="employee.name", read_only=True)

    class Meta:
        model = LeaveRequest
        fields = [
            "id",
            "uuid",
            "code",
            "employee",
            "employee_code",
            "employee_name",
            "leave_type",
            "from_date",
            "to_date",
            "days",
            "reason",
            "status",
            "applied_date",
            "approver_name",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        emp_val = data.get("employee") or data.get("employee_code")
        if emp_val and not str(emp_val).isdigit():
            emp_obj = (
                Employee.objects.filter(code__iexact=emp_val).first()
                or Employee.objects.filter(name__iexact=emp_val).first()
            )
            if emp_obj:
                data["employee"] = emp_obj.pk
            else:
                data.pop("employee", None)
        elif emp_val == "" or emp_val is None:
            data.pop("employee", None)
        return super().to_internal_value(data)

    def create(self, validated_data):
        code = validated_data.get("code")
        if not code:
            from django.utils import timezone
            year = timezone.now().year
            count = LeaveRequest.objects.count() + 1
            code = f"LV-{year}-{count:03d}"
            while LeaveRequest.objects.filter(code=code).exists():
                count += 1
                code = f"LV-{year}-{count:03d}"
            validated_data["code"] = code
        return super().create(validated_data)


class PayrollSlipSerializer(serializers.ModelSerializer):
    """Individual payslip serializer."""

    employee_code = serializers.CharField(source="employee.code", read_only=True)
    employee_name = serializers.CharField(source="employee.name", read_only=True)
    payroll_run_status = serializers.CharField(source="payroll_run.status", read_only=True)
    pf_applicable = serializers.BooleanField(source="employee.pf_applicable", read_only=True, default=True)
    esi_applicable = serializers.BooleanField(source="employee.esi_applicable", read_only=True, default=True)
    basic_pct = serializers.SerializerMethodField()
    hra_pct = serializers.SerializerMethodField()
    conveyance_pct = serializers.SerializerMethodField()
    special_pct = serializers.SerializerMethodField()
    expense_claims = serializers.SerializerMethodField()

    def _pct_of_gross(self, value, gross):
        if not gross or Decimal(str(gross)) <= Decimal("0"):
            return 0.0
        return round(float((Decimal(str(value or 0)) * Decimal("100")) / Decimal(str(gross))), 1)

    def get_basic_pct(self, obj):
        return self._pct_of_gross(obj.basic, obj.gross)

    def get_hra_pct(self, obj):
        return self._pct_of_gross(obj.hra, obj.gross)

    def get_conveyance_pct(self, obj):
        return self._pct_of_gross(obj.conveyance, obj.gross)

    def get_special_pct(self, obj):
        return self._pct_of_gross(obj.special, obj.gross)

    def get_expense_claims(self, obj):
        from django.db.models import Q

        qs = ExpenseClaim.objects.filter(employee=obj.employee, settlement_mode="Salary Payroll")
        if obj.payroll_run and obj.payroll_run.status == "Processed":
            qs = qs.filter(payroll_run=obj.payroll_run, status="Paid")
        else:
            qs = qs.filter(Q(status="Approved", payroll_run__isnull=True) | Q(payroll_run=obj.payroll_run))
        return [
            {"id": c.id, "code": c.code, "title": c.title, "amount": float(c.amount or 0)}
            for c in qs.order_by("expense_date", "id")[:10]
        ]

    class Meta:
        model = PayrollSlip
        fields = [
            "id",
            "uuid",
            "code",
            "payroll_run",
            "payroll_run_status",
            "employee",
            "employee_code",
            "employee_name",
            "pf_applicable",
            "esi_applicable",
            "basic_pct",
            "hra_pct",
            "conveyance_pct",
            "special_pct",
            "expense_claims",
            "month",
            "working_days",
            "lop_days",
            "basic",
            "role_allowance",
            "hra",
            "conveyance",
            "special",
            "overtime",
            "ta",
            "reimbursement",
            "adjust",
            "late_minutes",
            "late_deduction",
            "sandwich_lop_days",
            "pf",
            "esi",
            "pt",
            "tds",
            "advance",
            "gross",
            "deductions",
            "net",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]


class PayrollRunSerializer(serializers.ModelSerializer):
    """Monthly payroll run serializer."""

    slips = PayrollSlipSerializer(many=True, read_only=True)
    payment_account_code = serializers.CharField(source="payment_account.code", read_only=True)
    payment_account_name = serializers.CharField(source="payment_account.name", read_only=True)
    journal_entry_number = serializers.CharField(source="journal_entry.entry_number", read_only=True)

    class Meta:
        model = PayrollRun
        fields = [
            "id",
            "uuid",
            "code",
            "month",
            "status",
            "total_employees",
            "gross_amount",
            "deductions_amount",
            "net_amount",
            "processed_date",
            "processed_by",
            "payment_account",
            "payment_account_code",
            "payment_account_name",
            "journal_entry",
            "journal_entry_number",
            "slips",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]


class SalaryRevisionSerializer(serializers.ModelSerializer):
    """Serializes historical salary increment & revision log rows."""

    employee_code = serializers.CharField(source="employee.code", read_only=True)
    employee_name = serializers.CharField(source="employee.name", read_only=True)

    class Meta:
        model = SalaryRevision
        fields = [
            "id",
            "uuid",
            "employee",
            "employee_code",
            "employee_name",
            "effective_date",
            "change_type",
            "previous_gross",
            "new_gross",
            "reason",
            "approved_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]


class TravelClaimSerializer(serializers.ModelSerializer):
    """Travel claim serializer."""

    code = serializers.CharField(required=False, allow_blank=True)
    employee_code = serializers.CharField(source="employee.code", read_only=True)
    employee_name = serializers.CharField(source="employee.name", read_only=True)

    class Meta:
        model = TravelClaim
        fields = [
            "id",
            "uuid",
            "code",
            "employee",
            "employee_code",
            "employee_name",
            "claim_date",
            "from_location",
            "to_location",
            "via_locations",
            "start_time",
            "end_time",
            "start_latitude",
            "start_longitude",
            "end_latitude",
            "end_longitude",
            "route_geometry",
            "receipt_url",
            "km",
            "gps_km",
            "rate_per_km",
            "allowance",
            "purpose",
            "customer",
            "status",
            "vehicle",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "uuid", "created_at", "updated_at"]

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, "copy") else dict(data)
        emp_val = data.get("employee") or data.get("employee_code")
        if emp_val and not str(emp_val).isdigit():
            clean_str = str(emp_val).strip()
            slug_part = clean_str[4:].strip() if clean_str.upper().startswith("EMP-") else clean_str
            emp_obj = (
                Employee.objects.filter(code__iexact=clean_str).first()
                or Employee.objects.filter(name__iexact=clean_str).first()
                or Employee.objects.filter(email__iexact=clean_str).first()
                or Employee.objects.filter(name__icontains=slug_part).first()
            )
            if not emp_obj:
                raise serializers.ValidationError(
                    {"detail": f"No active employee profile found matching '{clean_str}'."}
                )
            data["employee"] = emp_obj.pk
        elif not emp_val:
            request = self.context.get("request")
            user = getattr(request, "user", None)
            emp_obj = None
            if user and getattr(user, "is_authenticated", False):
                u_email = str(getattr(user, "email", "") or "").strip()
                u_name = str(getattr(user, "name", "") or "").strip()
                if u_email:
                    emp_obj = Employee.objects.filter(email__iexact=u_email, is_active=True).first()
                if not emp_obj and u_name:
                    emp_obj = Employee.objects.filter(name__iexact=u_name, is_active=True).first()
            if not emp_obj:
                raise serializers.ValidationError(
                    {"detail": "No active employee profile is linked to your user account."}
                )
            data["employee"] = emp_obj.pk

        # Sanitize coordinate fields to max 6 decimal places to prevent DecimalField max_digits overflow
        for f in ["start_latitude", "start_longitude", "end_latitude", "end_longitude"]:
            if f in data and data[f] is not None and str(data[f]).strip() != "":
                try:
                    data[f] = f"{float(data[f]):.6f}"
                except (ValueError, TypeError):
                    data[f] = None

        return super().to_internal_value(data)

    def create(self, validated_data):
        code = validated_data.get("code")
        if not code:
            count = TravelClaim.objects.count() + 1
            code = f"TRV-{count:03d}"
            while TravelClaim.objects.filter(code=code).exists():
                count += 1
                code = f"TRV-{count:03d}"
            validated_data["code"] = code

        raw_vehicle = (validated_data.get("vehicle") or "").strip()
        if raw_vehicle in ("Two-wheeler", "Car", ""):
            raw_vehicle = "Own Vehicle"
        validated_data["vehicle"] = raw_vehicle

        policy = get_hr_policy_data()
        km = Decimal(str(validated_data.get("km") or 0))
        if raw_vehicle == "Company Vehicle":
            cfg_rate = Decimal(str(policy.get("company_vehicle_rate_per_km") or "0.00"))
        else:
            cfg_rate = Decimal(str(policy.get("own_vehicle_rate_per_km") or "6.00"))

        if not validated_data.get("rate_per_km"):
            validated_data["rate_per_km"] = cfg_rate.quantize(Decimal("0.01"))
        if km > Decimal("0") and not validated_data.get("allowance"):
            validated_data["allowance"] = (km * Decimal(str(validated_data["rate_per_km"]))).quantize(Decimal("0.01"))

        return super().create(validated_data)


class ExpenseClaimSerializer(serializers.ModelSerializer):
    """Serializer for employee out-of-pocket company expense reimbursement claims."""

    code = serializers.CharField(required=False, allow_blank=True)
    employee = serializers.PrimaryKeyRelatedField(
        queryset=Employee.objects.all(), required=False, allow_null=True
    )
    employee_code = serializers.CharField(source="employee.code", read_only=True)
    employee_name = serializers.CharField(source="employee.name", read_only=True)
    payroll_run_code = serializers.CharField(source="payroll_run.code", read_only=True, default=None)
    payment_account_name = serializers.CharField(source="payment_account.name", read_only=True, default=None)
    journal_entry_number = serializers.CharField(source="journal_entry.entry_number", read_only=True, default=None)
    receipt_url = serializers.SerializerMethodField()

    class Meta:
        model = ExpenseClaim
        fields = [
            "id",
            "uuid",
            "code",
            "employee",
            "employee_code",
            "employee_name",
            "expense_date",
            "expense_time",
            "category",
            "title",
            "amount",
            "receipt",
            "receipt_url",
            "notes",
            "status",
            "settlement_mode",
            "voucher_code",
            "approved_by",
            "approved_at",
            "rejection_reason",
            "payroll_run",
            "payroll_run_code",
            "payment_account",
            "payment_account_name",
            "journal_entry",
            "journal_entry_number",
            "paid_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "status",
            "settlement_mode",
            "voucher_code",
            "approved_by",
            "approved_at",
            "rejection_reason",
            "payroll_run",
            "payment_account",
            "journal_entry",
            "paid_at",
            "created_at",
            "updated_at",
        ]

    def get_receipt_url(self, obj) -> str | None:
        if not getattr(obj, "receipt", None):
            return None
        try:
            url = obj.receipt.url
            req = self.context.get("request")
            return req.build_absolute_uri(url) if req else url
        except Exception:
            return None

    def validate_receipt(self, value):
        if value and getattr(value, "size", 0) > 10 * 1024 * 1024:
            raise serializers.ValidationError("Receipt file cannot exceed 10 MB.")
        return value

    def create(self, validated_data):
        req = self.context.get("request")
        user = getattr(req, "user", None) if req else None
        if validated_data.get("employee") is None and user and getattr(user, "is_authenticated", False):
            emp_obj = None
            if getattr(user, "email", None):
                emp_obj = Employee.objects.filter(email__iexact=user.email, is_active=True).first()
            if not emp_obj and getattr(user, "name", None):
                emp_obj = Employee.objects.filter(name__iexact=user.name, is_active=True).first()
            if not emp_obj and (getattr(user, "is_superuser", False) or getattr(user, "is_staff", False)):
                emp_obj = Employee.objects.filter(is_active=True).first()
            if not emp_obj:
                raise serializers.ValidationError(
                    {"detail": "No active employee profile is linked to your user account."}
                )
            validated_data["employee"] = emp_obj

        if not validated_data.get("code"):
            count = ExpenseClaim.objects.count() + 1
            code = f"EXP-{count:04d}"
            while ExpenseClaim.objects.filter(code=code).exists():
                count += 1
                code = f"EXP-{count:04d}"
            validated_data["code"] = code
        return super().create(validated_data)
