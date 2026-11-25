"""
Serializers for HR and Payroll models.
Matches frontend types in src/data/hr.ts and enforces validation.
"""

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
    TravelClaim,
)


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
            "basic_salary",
            "hra",
            "conveyance",
            "special_allowance",
            "gross_salary",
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
        return value


class AttendanceAppealSerializer(serializers.ModelSerializer):
    """Serializer for outside-geofence attendance appeals."""

    employee = serializers.PrimaryKeyRelatedField(queryset=Employee.objects.all(), required=False)
    employee_code = serializers.CharField(source="employee.code", read_only=True)
    employee_name = serializers.CharField(source="employee.name", read_only=True)
    department_name = serializers.CharField(source="employee.department.name", read_only=True)
    branch_name = serializers.CharField(source="branch.name", read_only=True)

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

    class Meta:
        model = PayrollSlip
        fields = [
            "id",
            "uuid",
            "code",
            "payroll_run",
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
            "slips",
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
                or Employee.objects.filter(user__username__iexact=clean_str).first()
                or Employee.objects.filter(user__email__iexact=clean_str).first()
                or Employee.objects.filter(name__icontains=slug_part).first()
                or Employee.objects.filter(user__username__icontains=slug_part).first()
            )
            if not emp_obj:
                request = self.context.get("request")
                if request and request.user and request.user.is_authenticated:
                    emp_obj = (
                        Employee.objects.filter(user=request.user).first()
                        or Employee.objects.filter(name__iexact=request.user.get_full_name() or request.user.username).first()
                    )
            if not emp_obj and Employee.objects.exists():
                emp_obj = Employee.objects.first()

            if emp_obj:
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
