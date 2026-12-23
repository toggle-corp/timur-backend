"""
Bulk changes to deadlines, for users who can manage deadlines.
"""

import typing

from apps.api_token.scopes import ApiTokenScope
from apps.project.models import MANAGE_DEADLINES_PERM, Deadline
from apps.track.models import ChangeBatch, Contract
from apps.track.permissions import DEADLINE_PERMISSION_MESSAGE
from apps.track.serializers import DeadlineBatchCreateSerializer, DeadlineBatchUpdateSerializer

from .archivable import ArchivableChangeHandler
from .base import NON_FIELD, Action, BatchError, ItemInput, in_bulk_by_pk, register
from .google_calendar import GoogleCalendarChangeHandlerMixin


def _id_or_none(value: int | None) -> str | None:
    return None if value is None else str(value)


class DeadlineChangeHandler(GoogleCalendarChangeHandlerMixin, ArchivableChangeHandler):
    """
    A deadline belongs to a project, and optionally to a contract of that project. The archive rules of the project
    also apply to the contract
    """

    kind = ChangeBatch.Kind.DEADLINE
    model = Deadline
    label = "deadline"
    permission = MANAGE_DEADLINES_PERM
    permission_message = DEADLINE_PERMISSION_MESSAGE
    write_scope = ApiTokenScope.DEADLINE_WRITE
    create_serializer_class = DeadlineBatchCreateSerializer
    update_serializer_class = DeadlineBatchUpdateSerializer
    input_fields = {
        "name": "name",
        "description": "description",
        "project": "project",
        "contract": "contract",
        "isExternal": "is_external",
        "startDate": "start_date",
        "endDate": "end_date",
        "clientId": "client_id",
    }
    # The serializer checks these, and the batch sets the users on apply
    clean_exclude = ("project", "contract", "client_id", "created_by", "modified_by")
    client_id_used_message = "A deadline with this client id already exists."
    parent_field = "project"
    parent_label = "project"

    @typing.override
    def snapshot(self, instance: Deadline) -> dict:
        return {
            "name": instance.name,
            "description": instance.description,
            "project": str(instance.project_id),
            "contract": _id_or_none(instance.contract_id),
            "isExternal": instance.is_external,
            "startDate": instance.start_date.isoformat(),
            "endDate": instance.end_date.isoformat(),
            "isArchived": instance.is_archived,
            "clientId": instance.client_id,
        }

    @typing.override
    def load(self, target_ids: list[int], lock: bool = False) -> dict[int, typing.Any]:
        queryset = self.model.objects.select_related("project", "contract")
        if lock:
            # `lock_for_apply` locks the projects and contracts
            queryset = queryset.select_for_update(of=("self",))
        return in_bulk_by_pk(queryset, target_ids)

    @typing.override
    def lock_for_apply(self, batch: ChangeBatch):
        """
        Lock the projects, then the contracts, the batch's deadlines are in or move to
        """
        super().lock_for_apply(batch)
        contract_ids = {
            int(values["contract"])
            for values_pair in batch.items.values_list("before", "after")
            for values in values_pair
            if values is not None and values.get("contract") is not None
        }
        list(
            Contract.objects.select_for_update(no_key=True)
            .filter(pk__in=sorted(contract_ids))
            .order_by("pk")
            .values_list("pk", flat=True),
        )

    @typing.override
    def check(self, item: ItemInput, instance: Deadline, before: dict | None) -> list[BatchError]:
        """
        Besides the project rules: a contract must belong to the deadline's project, and a create, a restore, and a
        move to another contract, needs a contract that is not archived
        """
        errors = super().check(item, instance, before)
        if errors or instance.contract is None:
            return errors
        moved = before is None or (before["project"], before["contract"]) != (
            str(instance.project_id),
            _id_or_none(instance.contract_id),
        )
        if moved and instance.contract.project_id != instance.project_id:
            return [BatchError(item.index, "contract", ["The contract belongs to another project."])]
        new_contract = before is None or before["contract"] != _id_or_none(instance.contract_id)
        if new_contract and instance.contract.is_archived:
            return [BatchError(item.index, "contract", ["The contract is archived."])]
        return []

    @typing.override
    def change(
        self,
        item: ItemInput,
        instance: Deadline,
        before: dict,
        context: dict,
    ) -> tuple[typing.Any, list[BatchError]]:
        if (
            item.action == Action.UNARCHIVE
            and instance.is_archived
            and instance.contract is not None
            and instance.contract.is_archived
            and not instance.project.is_archived
        ):
            return None, [
                BatchError(
                    item.index,
                    NON_FIELD,
                    ["The deadline's contract is archived. Unarchive the contract first."],
                ),
            ]
        return super().change(item, instance, before, context)


deadline_handler = register(DeadlineChangeHandler())
