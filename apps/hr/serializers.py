"""
Serializers for HR and Payroll models.
Matches frontend types in src/data/hr.ts and enforces validation.
"""

import base64
from django.core.files.base import ContentFile
from rest_framework import serializers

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
            "hours_worked",
            "location",
            "latitude",
            "longitude",
            "accuracy_meters",
            "selfie",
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
            "month",
            "working_days",
            "lop_days",
            "basic",
            "hra",
            "conveyance",
            "special",
            "overtime",
            "ta",
            "adjust",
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
        return super().create(validated_data)
