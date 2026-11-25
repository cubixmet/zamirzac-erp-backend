"""
Management command to populate standard enterprise ERP roles and 16x6 permission matrices.
Idempotent: updates existing roles if present, or creates them. Zero mock user data.
"""

from django.core.management.base import BaseCommand
from apps.core.models import Role


class Command(BaseCommand):
    help = "Populate standard enterprise RBAC roles and permission matrices into the database."

    def handle(self, *args, **options):
        self.stdout.write("Populating standard ERP roles...")

        perm_modules = [
            "Dashboard", "Accounting", "Sales", "Quotations", "Purchase",
            "Inventory", "Manufacturing", "GST", "CRM", "Payroll",
            "Reports", "Employees", "Attendance", "Automation", "Documents", "Settings"
        ]
        perm_actions = ["View", "Create", "Edit", "Delete", "Approve", "Export"]

        def build_matrix(spec):
            """
            Builds a full 16x6 matrix dict from short codes:
            V = View, C = Create, E = Edit, D = Delete, A = Approve, X = Export
            """
            letter_map = {
                "V": "View",
                "C": "Create",
                "E": "Edit",
                "D": "Delete",
                "A": "Approve",
                "X": "Export",
            }
            matrix = {}
            for mod in perm_modules:
                allowed_str = spec.get(mod, "")
                matrix[mod] = {
                    act: (letter in allowed_str)
                    for letter, act in [("V", "View"), ("C", "Create"), ("E", "Edit"), ("D", "Delete"), ("A", "Approve"), ("X", "Export")]
                }
            return matrix

        roles_definitions = [
            {
                "name": "Administrator",
                "description": "Full administrative access to every module, user management, and system settings.",
                "is_system": True,
                "spec": {mod: "VCEDAX" for mod in perm_modules},
            },
            {
                "name": "Accounts & Finance Manager",
                "description": "Manages financial books, GST compliance, vendor bills, customer receipts, and payroll.",
                "is_system": False,
                "spec": {
                    "Dashboard": "V",
                    "Accounting": "VCEDAX",
                    "GST": "VCEAX",
                    "Payroll": "VCEAX",
                    "Reports": "VX",
                    "Sales": "VX",
                    "Quotations": "V",
                    "Purchase": "VAX",
                    "Documents": "VCEX",
                    "Attendance": "VC",
                },
            },
            {
                "name": "Sales & CRM Manager",
                "description": "Handles school & enterprise customer accounts, leads, quotations, and sales invoices.",
                "is_system": False,
                "spec": {
                    "Dashboard": "V",
                    "Sales": "VCEX",
                    "Quotations": "VCEAX",
                    "CRM": "VCEX",
                    "Inventory": "V",
                    "Reports": "VX",
                    "Documents": "VCX",
                    "Attendance": "VC",
                },
            },
            {
                "name": "Production & Inventory Supervisor",
                "description": "Supervises card printing, production lines, BOMs, raw material issues, and inventory stock.",
                "is_system": False,
                "spec": {
                    "Dashboard": "V",
                    "Manufacturing": "VCEAX",
                    "Inventory": "VCEX",
                    "Purchase": "VC",
                    "Reports": "VX",
                    "Documents": "VC",
                    "Attendance": "VCA",
                },
            },
            {
                "name": "HR & Payroll Officer",
                "description": "Manages employee records, biometric/mobile attendance, leave requests, and payroll runs.",
                "is_system": False,
                "spec": {
                    "Dashboard": "V",
                    "Employees": "VCEDX",
                    "Attendance": "VCEAX",
                    "Payroll": "VCEX",
                    "Automation": "VC",
                    "Documents": "VCEX",
                    "Reports": "VX",
                },
            },
            {
                "name": "Store Keeper & Logistics",
                "description": "Manages warehouse stock movements, inward receipts from vendors, and delivery dispatch.",
                "is_system": False,
                "spec": {
                    "Dashboard": "V",
                    "Inventory": "VCE",
                    "Purchase": "VC",
                    "Manufacturing": "V",
                    "Documents": "VC",
                    "Attendance": "VC",
                },
            },
            {
                "name": "General Staff",
                "description": "Standard employee portal for clock-in/out attendance, leave requests, personal payslips, and company directory.",
                "is_system": False,
                "spec": {
                    "Dashboard": "V",
                    "Attendance": "VC",
                    "Employees": "V",
                    "Payroll": "V",
                    "Documents": "VC",
                },
            },
        ]

        created_count = 0
        updated_count = 0

        for role_data in roles_definitions:
            matrix = build_matrix(role_data["spec"])
            obj, created = Role.objects.update_or_create(
                name=role_data["name"],
                defaults={
                    "description": role_data["description"],
                    "is_system": role_data["is_system"],
                    "matrix": matrix,
                },
            )
            if created:
                created_count += 1
                self.stdout.write(self.style.SUCCESS(f"Created role: {obj.name}"))
            else:
                updated_count += 1
                self.stdout.write(self.style.SUCCESS(f"Updated role: {obj.name}"))

        self.stdout.write(
            self.style.SUCCESS(
                f"Role setup complete. Total: {created_count + updated_count} roles (Created: {created_count}, Updated: {updated_count})"
            )
        )
