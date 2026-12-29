"""The user the standalone dashboard puts on requests that passed its own auth check."""

from django.contrib.auth.models import AnonymousUser


class DashboardUser(AnonymousUser):
    """A staff user that exists only in memory, so the dashboard needs no user table.

    The dashboard views only check `is_active` and `is_staff`, so no permissions are granted.
    That also keeps every model out of the admin's app list, whose URLs `--auth link` doesn't mount.
    """

    # django-stubs types AnonymousUser's attributes as the literal values it sets.
    username = 'dashboard'  # type: ignore[assignment]
    is_active = True  # type: ignore[assignment]
    is_staff = True  # type: ignore[assignment]

    @property
    def is_anonymous(self):
        return False

    @property
    def is_authenticated(self):
        return True

    # Answered here rather than by the auth backends: ModelBackend only skips its permission
    # queries for inactive or anonymous users, and this user is neither.
    def has_perm(self, perm, obj=None):
        return False

    def has_module_perms(self, module):
        return False
