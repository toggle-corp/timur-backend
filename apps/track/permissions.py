from strawberry_django.permissions import HasPerm

from .models import MANAGE_ALL_TIME_ENTRIES_PERM


def time_entry_managers_only() -> HasPerm:
    """
    Superusers and users with the permission to manage all time entries
    """
    return HasPerm(
        MANAGE_ALL_TIME_ENTRIES_PERM,
        message="Only users who can manage all time entries can access this",
        use_directives=False,
        fail_silently=False,
        with_superuser=True,
    )
