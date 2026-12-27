from rest_framework.permissions import SAFE_METHODS, BasePermission


class IsAdminOrSuperuser(BasePermission):
    """
    Full access for admins (is_staff=True) and superusers.
    Accounts are an admin-level concern — same permission model as
    cash_management (Investors, cash adjustments).
    """
    message = "Only admins or superusers can perform this action."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.is_staff
        )


class IsAdminOrSuperuserOrReadOnly(BasePermission):
    """
    Any authenticated user may read (the account list is needed to record a
    billing payment); writes stay admin/superuser only.
    """
    message = "Only admins or superusers can perform this action."

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        return request.method in SAFE_METHODS or request.user.is_staff
