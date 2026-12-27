from rest_framework.permissions import BasePermission


class IsAdminOrSuperuser(BasePermission):
    """
    Admins (is_staff=True) and superusers. Guards the local backup downloads,
    which contain the whole database. Remote backups, stats and history are
    open to any logged-in user.
    """
    message = "Only admins or superusers can download backups."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.is_staff
        )
