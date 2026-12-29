from strawberry_django.permissions import HasPerm

from apps.common.models import MANAGE_EVENTS_PERM
from apps.project.models import MANAGE_DEADLINES_PERM, MANAGE_PROJECTS_PERM
from apps.standup.models import MANAGE_QUOTES_PERM

from .models import (
    MANAGE_ALL_TIME_ENTRIES_PERM,
    MANAGE_CONTRACTS_PERM,
    MANAGE_TASKS_PERM,
    VIEW_ALL_TIME_ENTRIES_PERM,
)

TIME_ENTRY_PERMISSION_MESSAGE = "Only users who can manage all time entries can access this"
TIME_ENTRY_READ_PERMISSION_MESSAGE = "Only users who can view or manage all time entries can access this"
TASK_PERMISSION_MESSAGE = "Only users who can manage tasks can access this"
CONTRACT_PERMISSION_MESSAGE = "Only users who can manage contracts can access this"
PROJECT_PERMISSION_MESSAGE = "Only users who can manage projects can access this"
DEADLINE_PERMISSION_MESSAGE = "Only users who can manage deadlines can access this"
EVENT_PERMISSION_MESSAGE = "Only users who can manage events can access this"
QUOTE_PERMISSION_MESSAGE = "Only users who can manage quotes can access this"
CHANGE_BATCH_PERMISSION_MESSAGE = (
    "Only users who can manage all time entries, tasks, contracts, projects, deadlines, events or quotes can access this"
)

# Permissions that let a user read every user's leave and time entry sums
TIME_ENTRY_READ_PERMS = [VIEW_ALL_TIME_ENTRIES_PERM, MANAGE_ALL_TIME_ENTRIES_PERM]

# Permissions that let a user plan, apply and read change batches, one per kind
CHANGE_BATCH_PERMS = [
    MANAGE_ALL_TIME_ENTRIES_PERM,
    MANAGE_TASKS_PERM,
    MANAGE_CONTRACTS_PERM,
    MANAGE_PROJECTS_PERM,
    MANAGE_DEADLINES_PERM,
    MANAGE_EVENTS_PERM,
    MANAGE_QUOTES_PERM,
]


def _managers_only(perms: str | list[str], message: str) -> HasPerm:
    return HasPerm(
        perms,
        message=message,
        use_directives=False,
        fail_silently=False,
        any_perm=True,
        with_superuser=True,
    )


def time_entry_managers_only() -> HasPerm:
    """
    Superusers and users with the permission to manage all time entries
    """
    return _managers_only(MANAGE_ALL_TIME_ENTRIES_PERM, TIME_ENTRY_PERMISSION_MESSAGE)


def time_entry_viewers_only() -> HasPerm:
    """
    Superusers and users with the permission to view or to manage all time entries. For leave and time entry
    sums, not for single time entries
    """
    return _managers_only(TIME_ENTRY_READ_PERMS, TIME_ENTRY_READ_PERMISSION_MESSAGE)


def task_managers_only() -> HasPerm:
    return _managers_only(MANAGE_TASKS_PERM, TASK_PERMISSION_MESSAGE)


def contract_managers_only() -> HasPerm:
    return _managers_only(MANAGE_CONTRACTS_PERM, CONTRACT_PERMISSION_MESSAGE)


def project_managers_only() -> HasPerm:
    return _managers_only(MANAGE_PROJECTS_PERM, PROJECT_PERMISSION_MESSAGE)


def deadline_managers_only() -> HasPerm:
    return _managers_only(MANAGE_DEADLINES_PERM, DEADLINE_PERMISSION_MESSAGE)


def event_managers_only() -> HasPerm:
    return _managers_only(MANAGE_EVENTS_PERM, EVENT_PERMISSION_MESSAGE)


def quote_managers_only() -> HasPerm:
    return _managers_only(MANAGE_QUOTES_PERM, QUOTE_PERMISSION_MESSAGE)


def change_batch_managers_only() -> HasPerm:
    """
    Superusers and users who can manage at least one kind of change batch
    """
    return _managers_only(CHANGE_BATCH_PERMS, CHANGE_BATCH_PERMISSION_MESSAGE)
