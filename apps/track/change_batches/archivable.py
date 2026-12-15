"""
Rules shared by the records a batch can create, update, archive and unarchive, but not delete: tasks and contracts.
"""

import typing

from django.db import models

from apps.common.models import UserResource
from apps.track.models import ChangeBatch
from apps.user.models import User

from .base import NON_FIELD, Action, BatchError, ChangeHandler, ItemInput, in_bulk_by_pk


class ArchivableChangeHandler(ChangeHandler):
    """
    A handler for a `UserResource` with `is_archived` and a unique `client_id`, below a parent that can be archived
    """

    item_actions = {
        "create": Action.CREATE,
        "update": Action.UPDATE,
        "archive": Action.ARCHIVE,
        "unarchive": Action.UNARCHIVE,
    }
    client_id_unique_in_db = True
    parent_field: typing.ClassVar[str]
    """Foreign key to the parent, e.g. `contract` for a task"""
    parent_label: typing.ClassVar[str]
    reject_move_to_archived_parent: typing.ClassVar[bool]
    """An update that moves the target to an archived parent is an error"""

    @typing.override
    def load(self, target_ids: list[int], lock: bool = False) -> dict[int, typing.Any]:
        queryset = self.model.objects.select_related(self.parent_field)
        if lock:
            # `lock_for_apply` locks the parents
            queryset = queryset.select_for_update(of=("self",))
        return in_bulk_by_pk(queryset, target_ids)

    @typing.override
    def lock_for_apply(self, batch: ChangeBatch):
        """
        Lock the parents the batch's items are in or move to, in id order. A concurrent archive of one of these
        parents waits for this transaction, and the archive checks of the apply read the parents after the lock
        """
        parent_ids = {
            int(values[self.parent_field])
            for values_pair in batch.items.values_list("before", "after")
            for values in values_pair
            if values is not None
        }
        parent_model = typing.cast("type[models.Model]", self.model._meta.get_field(self.parent_field).related_model)
        list(
            parent_model._default_manager.select_for_update(no_key=True)
            .filter(pk__in=parent_ids)
            .order_by("pk")
            .values_list("pk", flat=True),
        )

    @typing.override
    def save(self, instance: UserResource, action: int, actor: User):
        if action == Action.CREATE:
            instance.created_by = actor
        instance.modified_by = actor
        instance.save()

    def parent(self, instance) -> models.Model:
        return getattr(instance, self.parent_field)

    def parent_archived_error(self, index: int) -> BatchError:
        return BatchError(index, self.parent_field, [f"The {self.parent_label} is archived."])

    @typing.override
    def check(self, item: ItemInput, instance, before: dict | None) -> list[BatchError]:
        """
        A create, and a move to another parent when `reject_move_to_archived_parent` is set, needs a parent that
        is not archived
        """
        if before is None:
            checked = True
        else:
            moved = before[self.parent_field] != str(getattr(instance, f"{self.parent_field}_id"))
            checked = moved and self.reject_move_to_archived_parent
        if checked and self.parent(instance).is_archived:  # type: ignore[reportAttributeAccessIssue]
            return [self.parent_archived_error(item.index)]
        return []

    @typing.override
    def change(self, item: ItemInput, instance, before: dict, context: dict) -> tuple[typing.Any, list[BatchError]]:
        if item.action == Action.ARCHIVE:
            if instance.is_archived:
                return None, [BatchError(item.index, NON_FIELD, [f"The {self.label} is already archived."])]
            instance.is_archived = True
            return instance, []
        if item.action == Action.UNARCHIVE:
            if not instance.is_archived:
                return None, [BatchError(item.index, NON_FIELD, [f"The {self.label} is not archived."])]
            if self.parent(instance).is_archived:  # type: ignore[reportAttributeAccessIssue]
                return None, [
                    BatchError(
                        item.index,
                        NON_FIELD,
                        [f"The {self.label}'s {self.parent_label} is archived. Unarchive the {self.parent_label} first."],
                    ),
                ]
            instance.is_archived = False
            return instance, []
        return super().change(item, instance, before, context)
