from rest_framework.permissions import BasePermission, SAFE_METHODS


class IsAuthenticated(BasePermission):
    """All authenticated users — used for every billing action except deleting a payment."""

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)


class IsAdminOrSuperuserOrReadOnly(BasePermission):
    """Read for all authenticated, write for admin/superuser. Used to delete payments."""

    message = "Only admins or superusers can delete payments."

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.method in SAFE_METHODS:
            return True
        return request.user.is_staff


class CustomerEditDeleteAdminOnly(IsAdminOrSuperuserOrReadOnly):
    """Read for all authenticated, edit/delete a customer for admin/superuser."""

    message = "Only admins or superusers can edit or delete customers."
