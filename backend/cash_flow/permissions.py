from rest_framework.permissions import SAFE_METHODS, BasePermission


class IsAdminOrSuperuser(BasePermission):
    """
    Full access for admins (is_staff=True) and superusers.
    Normal users have zero access to cash flow app.
    """
    message = "Only admins or superusers can access cash flow data."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.is_staff
        )

class IsAdminOrCreateOnly(BasePermission):
    """
    Any authenticated user may view and create; editing and deleting stay
    admin/superuser only.
    """
    message = "Only admins or superusers can edit or delete."

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        return request.method in (*SAFE_METHODS, "POST") or request.user.is_staff
