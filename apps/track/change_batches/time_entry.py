"""
Bulk changes to the time entries of any user, for users who can manage all time entries. Items are validated with
the same rules as an owner's edit.
"""

import typing

from django.utils import timezone

from apps.api_token.scopes import ApiTokenScope
from apps.track.models import MANAGE_ALL_TIME_ENTRIES_PERM, ChangeBatch, Task, TimeEntry
from apps.track.permissions import TIME_ENTRY_PERMISSION_MESSAGE
from apps.track.serializers import (
    TimeEntryBatchCreateSerializer,
    TimeEntryBatchRestoreSerializer,
    TimeEntryBatchUpdateSerializer,
)
from apps.user.models import User

from .base import Action, BatchError, ChangeHandler, ItemInput, RestoreSources, register


class TimeEntryChangeHandler(ChangeHandler):
    kind = ChangeBatch.Kind.TIME_ENTRY
    model = TimeEntry
    label = "time entry"
    permission = MANAGE_ALL_TIME_ENTRIES_PERM
    permission_message = TIME_ENTRY_PERMISSION_MESSAGE
    write_scope = ApiTokenScope.TIME_ENTRY_WRITE
    create_serializer_class = TimeEntryBatchCreateSerializer
    update_serializer_class = TimeEntryBatchUpdateSerializer
    restore_serializer_class = TimeEntryBatchRestoreSerializer
    item_actions = {"create": Action.CREATE, "update": Action.UPDATE, "delete": Action.DELETE, "restore": Action.RESTORE}
    input_fields = {
        "user": "user",
        "task": "task",
        "date": "date",
        "type": "type",
        "description": "description",
        "status": "status",
        "duration": "duration",
        "startTime": "start_time",
        "billedContract": "billed_contract",
        "clientId": "client_id",
    }
    # The serializer checks these, and existing entries may hold client ids that aren't ULIDs
    clean_exclude = ("user", "task", "billed_contract", "client_id")
    client_id_used_message = "The user already has a time entry with this client id."

    @typing.override
    def snapshot(self, instance: TimeEntry) -> dict:
        return {
            "user": str(instance.user_id),
            "task": str(instance.task_id),
            "date": instance.date.isoformat(),
            "type": TimeEntry.Type(instance.type).name if instance.type is not None else None,
            "status": TimeEntry.Status(instance.status).name,
            "description": instance.description,
            "duration": instance.duration,
            "startTime": instance.start_time.isoformat() if instance.start_time is not None else None,
            "clientId": instance.client_id,
            "durationAdjustment": instance.duration_adjustment,
            "isBillable": instance.is_billable,
            "billedContract": str(instance.billed_contract_id) if instance.billed_contract_id is not None else None,
        }

    @typing.override
    def restore_snapshot(self, instance: TimeEntry) -> dict:
        return {"createdAt": instance.created_at.isoformat()}

    @typing.override
    def restore_defaults(self, actor: User) -> dict:
        return {**super().restore_defaults(actor), "createdAt": timezone.now().isoformat()}

    @typing.override
    def restore_check(self, item: ItemInput, instance: TimeEntry) -> list[BatchError]:
        if instance.task.is_archived:
            return [BatchError(item.index, "task", ["The task is archived."])]
        return []

    @typing.override
    def prepare_restore(self, item: ItemInput, instance: TimeEntry, values: dict, sources: RestoreSources, actor: User):
        super().prepare_restore(item, instance, values, sources, actor)
        instance.duration_adjustment = values.get("durationAdjustment")
        instance.is_billable = values.get("isBillable", True)

    @typing.override
    def snapshot_to_input(self, values: dict, keys: typing.Iterable[str]) -> dict:
        data = {}
        for key in keys:
            value = values[key]
            if key == "type" and value is not None:
                value = TimeEntry.Type[value].value
            elif key == "status":
                value = TimeEntry.Status[value].value
            data[self.input_fields[key]] = value
        return data

    @typing.override
    def item_user_id(self, instance: TimeEntry) -> int | None:
        return instance.user_id

    @typing.override
    def client_id_key(self, instance: TimeEntry) -> typing.Hashable:
        # Client ids are unique per user
        return (instance.user_id, instance.client_id)

    @typing.override
    def used_client_id_keys(self, client_ids: set[str]) -> set:
        return set(TimeEntry.objects.filter(client_id__in=client_ids).values_list("user_id", "client_id").order_by())

    @typing.override
    def lock_for_apply(self, batch: ChangeBatch):
        """
        Lock the users the batch creates or restores entries for, then the tasks its entries are in or move to, each in
        id order. A concurrent apply that creates entries for one of these users waits for this transaction, so its
        client id check sees the entries written here. A concurrent delete or archive of one of these tasks waits too,
        and the task checks of the apply read the tasks after the lock
        """
        user_ids = batch.items.filter(action__in=(Action.CREATE, Action.RESTORE)).values("user_id")
        list(User.objects.select_for_update().filter(pk__in=user_ids).order_by("pk").values_list("pk", flat=True))
        task_ids = {
            int(values["task"])
            for values_pair in batch.items.values_list("before", "after")
            for values in values_pair
            if values is not None
        }
        list(
            Task.objects.select_for_update(no_key=True)
            .filter(pk__in=sorted(task_ids))
            .order_by("pk")
            .values_list("pk", flat=True),
        )


time_entry_handler = register(TimeEntryChangeHandler())
