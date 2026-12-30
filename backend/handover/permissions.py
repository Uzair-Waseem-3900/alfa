from rest_framework.permissions import SAFE_METHODS, BasePermission


class PersonEditDeleteAdminOnly(BasePermission):
    """Any authenticated user may read a person; edit/delete is admin/superuser only."""

    message = "Only admins or superusers can edit or delete persons."

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        return request.method in SAFE_METHODS or request.user.is_staff
