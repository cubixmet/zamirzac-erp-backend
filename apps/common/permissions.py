"""
Declarative RBAC permission class mapping DRF views to frontend access matrix.
Conforms to src/lib/access.tsx contract.
"""

from rest_framework.permissions import BasePermission

ACTION_MAP = {
    "list": "View",
    "retrieve": "View",
    "create": "Create",
    "update": "Edit",
    "partial_update": "Edit",
    "destroy": "Delete",
    "export": "Export",
    "approve": "Approve",
    # Financial and Bank Account Management Actions
    "set_primary": "Edit",
    "verify": "Approve",
    "reject_verification": "Approve",
    "approve_shared_account": "Approve",
    "submit_for_approval": "Edit",
    "reject": "Approve",
    "cancel": "Edit",
    "recall": "Approve",
    "allocate_bills": "Edit",
    "reconcile": "Edit",
    "send_po_email": "Create",
    "send_remittance_email": "Create",
}


class HasERPModulePermission(BasePermission):
    """
    Checks whether the requesting user's assigned Role grants permission
    for the specific module and action.

    Usage on DRF ViewSets:
        class BranchViewSet(viewsets.ModelViewSet):
            permission_classes = [HasERPModulePermission]
            erp_module = "Settings"
    """

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False

        # Superusers bypass granular checks
        if getattr(user, "is_superuser", False):
            return True

        module = getattr(view, "erp_module", None)
        modules = getattr(view, "erp_modules", None)
        if modules is None:
            modules = [module] if module else []

        if not modules:
            # Fail closed: views using HasERPModulePermission must explicitly declare erp_module(s)
            return False

        method_map = {
            "GET": "View",
            "POST": "Create",
            "PUT": "Edit",
            "PATCH": "Edit",
            "DELETE": "Delete",
        }
        action_name = getattr(view, "action", None)
        custom_action_map = getattr(view, "action_permissions_map", {})

        if action_name and action_name in custom_action_map:
            perm_action = custom_action_map[action_name]
        elif action_name and action_name in ACTION_MAP:
            perm_action = ACTION_MAP[action_name]
        else:
            perm_action = method_map.get(request.method, "View")

        role = getattr(user, "role", None)
        if not role:
            return False

        matrix = getattr(role, "matrix", {})
        if not isinstance(matrix, dict):
            return False

        return any(
            isinstance(matrix.get(m), dict) and bool(matrix[m].get(perm_action, False))
            for m in modules
        )



class CanViewFullBankDetails(BasePermission):
    """
    Strict least-privilege evaluator for viewing unmasked bank account details.
    Default-deny:
    - Normal users must have role.matrix[module]['custom_actions']['ViewFullBankDetails'] == True.
    - Superusers DO NOT silently bypass without an explicit role claim or an audited
      emergency break-glass justification (>= 15 characters) via request.data['justification'].
    """

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False

        # Check explicit role claim across Purchase and Accounting modules
        role = getattr(user, "role", None)
        if role and isinstance(getattr(role, "matrix", None), dict):
            matrix = role.matrix
            for module in ["Purchase", "Accounting"]:
                module_matrix = matrix.get(module, {})
                if isinstance(module_matrix, dict):
                    custom_actions = module_matrix.get("custom_actions", {})
                    if isinstance(custom_actions, dict) and custom_actions.get("ViewFullBankDetails") is True:
                        return True

        # Audited break-glass for superusers: strictly requires >= 15 chars explanation
        if getattr(user, "is_superuser", False):
            justification = ""
            if hasattr(request, "data") and isinstance(request.data, dict):
                justification = str(request.data.get("justification", "")).strip()
            if len(justification) >= 15:
                request._break_glass_justification = justification
                return True

        return False
