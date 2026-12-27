from rest_framework.permissions import BasePermission


class IsAdminOrSuperuser(BasePermission):
    """
    Admins (is_staff=True) and superusers only. Guards opening or cancelling a
    single purchase request; the rest of b2b is open to any logged-in user.
    """
    message = "Only admins or superusers can perform this action."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.is_staff
        )


class IsSignedPartner(BasePermission):
    """Only a request that passed SignedPartnerAuthentication (see authentication.py)."""

    def has_permission(self, request, view):
        return bool(getattr(request.user, "is_b2b_partner", False))
