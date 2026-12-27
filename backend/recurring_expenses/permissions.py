from rest_framework.permissions import SAFE_METHODS, BasePermission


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
