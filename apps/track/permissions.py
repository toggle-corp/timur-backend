from strawberry_django.permissions import HasPerm

from .models import MANAGE_ALL_TIME_ENTRIES_PERM

TIME_ENTRY_PERMISSION_MESSAGE = "Only users who can manage all time entries can access this"
CHANGE_BATCH_PERMISSION_MESSAGE = TIME_ENTRY_PERMISSION_MESSAGE

# Permissions that let a user plan, apply and read change batches, one per kind
CHANGE_BATCH_PERMS = [MANAGE_ALL_TIME_ENTRIES_PERM]


def time_entry_managers_only() -> HasPerm:
    """
    Superusers and users with the permission to manage all time entries
    """
    return HasPerm(
        MANAGE_ALL_TIME_ENTRIES_PERM,
        message=TIME_ENTRY_PERMISSION_MESSAGE,
        use_directives=False,
        fail_silently=False,
        with_superuser=True,
    )


def change_batch_managers_only() -> HasPerm:
    """
    Superusers and users who can manage at least one kind of change batch
    """
    return HasPerm(
        CHANGE_BATCH_PERMS,
        message=CHANGE_BATCH_PERMISSION_MESSAGE,
        use_directives=False,
        fail_silently=False,
        any_perm=True,
        with_superuser=True,
    )
