"""
Admin groups and their permissions. `sync_groups` makes the database match `GROUPS`
"""

import dataclasses
import logging
import typing

from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.db import DEFAULT_DB_ALIAS, connections, transaction

logger = logging.getLogger(__name__)

PROJECT_MANAGER = "Project Manager"
QUOTE_MANAGER = "Quote Manager"
HR = "HR"

# Name of an existing group that becomes the group in the value, when that group doesn't exist yet
RENAMED_GROUPS = {
    "Project Managers": PROJECT_MANAGER,
}


def _model_perms(app_label: str, models: typing.Iterable[str], actions: typing.Iterable[str]) -> list[str]:
    return [f"{app_label}.{action}_{model}" for model in models for action in actions]


ALL_ACTIONS = ("add", "change", "delete", "view")

# Group name -> `app_label.codename` of every permission of the group
GROUPS: dict[str, list[str]] = {
    PROJECT_MANAGER: [
        *_model_perms(
            "project",
            ("client", "contractor", "deadline", "project", "projectrepository", "projectslackchannel"),
            ALL_ACTIONS,
        ),
        *_model_perms("track", ("contract", "contractchange", "task"), ALL_ACTIONS),
        *_model_perms("common", ("event",), ALL_ACTIONS),
        *_model_perms("track", ("timeentry",), ("add", "change", "view")),
        # Change batches through the API, one permission per kind
        "track.manage_all_time_entries",
        "track.manage_tasks",
        "track.manage_contracts",
        "project.manage_projects",
        "project.manage_deadlines",
        "common.manage_events",
        "standup.manage_quotes",
        *_model_perms("track", ("changebatch", "changebatchitem"), ("view",)),
        # The user admin limits which fields a non-superuser can change
        *_model_perms("user", ("user",), ("view", "change")),
        *_model_perms("journal", ("journal", "journalavailabilityhistory"), ("view",)),
        *_model_perms("standup", ("quote", "standupgatheraroundmedia", "dailyuserstandup"), ("view",)),
    ],
    QUOTE_MANAGER: [
        *_model_perms("standup", ("quote", "standupgatheraroundmedia"), ("add", "change", "view")),
        "standup.manage_quotes",
        *_model_perms("track", ("changebatch", "changebatchitem"), ("view",)),
    ],
    # Leave and time entry sums of every user through the API. No admin pages
    HR: [
        "track.view_all_time_entries",
    ],
}


class MissingPermissionsError(Exception):
    def __init__(self, missing: list[str]):
        self.missing = missing
        super().__init__(f"Permissions in the group map don't exist: {', '.join(missing)}")


@dataclasses.dataclass
class GroupChange:
    group: str
    created: bool = False
    renamed_from: str | None = None
    added: list[str] = dataclasses.field(default_factory=list)
    removed: list[str] = dataclasses.field(default_factory=list)

    def lines(self) -> list[str]:
        lines = []
        if self.renamed_from:
            lines.append(f"Rename group {self.renamed_from!r} to {self.group!r}")
        elif self.created:
            lines.append(f"Create group {self.group!r}")
        lines.extend(f"{self.group}: add {perm}" for perm in self.added)
        lines.extend(f"{self.group}: remove {perm}" for perm in self.removed)
        return lines

    def summary(self) -> str:
        if self.renamed_from:
            action = f"renamed from {self.renamed_from!r}, "
        elif self.created:
            action = "created, "
        else:
            action = ""
        return f"{self.group!r}: {action}{len(self.added)} permissions added, {len(self.removed)} removed"


def _perm_name(perm: Permission) -> str:
    return f"{perm.content_type.app_label}.{perm.codename}"


def _load_permissions(using: str) -> dict[str, Permission]:
    """
    Permissions of the group map, by `app_label.codename`. Raises `MissingPermissionsError` when any doesn't exist
    """
    wanted = {perm for perms in GROUPS.values() for perm in perms}
    app_labels = {perm.split(".", 1)[0] for perm in wanted}
    found = {
        _perm_name(perm): perm
        for perm in Permission.objects.using(using)
        .filter(content_type__app_label__in=app_labels)
        .select_related("content_type")
    }
    missing = sorted(wanted - found.keys())
    if missing:
        raise MissingPermissionsError(missing)
    return {name: found[name] for name in wanted}


def _get_group(name: str, using: str, dry_run: bool) -> tuple[Group | None, GroupChange]:
    """
    The existing group of the name, or the group it replaces. `None` when neither exists
    """
    change = GroupChange(group=name)
    groups = Group.objects.using(using)
    if group := groups.filter(name=name).first():
        return group, change
    old_name = next((old for old, new in RENAMED_GROUPS.items() if new == name), None)
    if old_name and (group := groups.filter(name=old_name).first()):
        change.renamed_from = old_name
        if not dry_run:
            group.name = name
            group.save(update_fields=("name",), using=using)
        return group, change
    change.created = True
    if dry_run:
        return None, change
    return groups.create(name=name), change


def sync_groups(*, dry_run: bool = False, using: str = DEFAULT_DB_ALIAS) -> list[GroupChange]:
    """
    Make the groups in `GROUPS` exist with exactly their permissions. Leaves other groups, and every user's groups
    and flags, as they are. Returns the change of each group that changes
    """
    permissions = _load_permissions(using)
    changes = []
    with transaction.atomic(using=using):
        for name, perm_names in GROUPS.items():
            group, change = _get_group(name, using, dry_run)
            current = {_perm_name(perm): perm for perm in group.permissions.select_related("content_type")} if group else {}
            wanted = set(perm_names)
            change.added = sorted(wanted - current.keys())
            change.removed = sorted(current.keys() - wanted)
            if group and not dry_run:
                group.permissions.add(*(permissions[perm] for perm in change.added))
                group.permissions.remove(*(current[perm] for perm in change.removed))
            if change.lines():
                changes.append(change)
    return changes


def sync_groups_after_migrate(sender, using: str = DEFAULT_DB_ALIAS, **_):
    """
    `post_migrate` receiver. Runs once per `migrate`, on the signal of the last app, when every app has created
    its permissions. Skips when the auth tables don't exist yet, and with a warning when a permission of the map
    doesn't exist, as after a partial migrate
    """
    from django.apps import apps

    last_app = [app for app in apps.get_app_configs() if app.models_module is not None][-1]
    if sender is not last_app:
        return
    tables = set(connections[using].introspection.table_names())
    missing_tables = sorted(
        {model._meta.db_table for model in (Permission, Group, Group.permissions.through, ContentType)} - tables,
    )
    if missing_tables:
        logger.info("Skipped syncing the admin groups: tables don't exist yet: %s", ", ".join(missing_tables))
        return
    try:
        changes = sync_groups(using=using)
    except MissingPermissionsError as e:
        logger.warning("Skipped syncing the admin groups: %s", e)
        return
    for change in changes:
        logger.info("Synced admin group %s", change.summary())
