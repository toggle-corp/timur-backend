"""
Bulk changes to contracts, for users who can manage contracts.

A contract that moves to another project takes its deadlines, archived ones included, along: each moved deadline is
a follow-on item of the contract's item, of kind deadline. Moving deadlines needs the permission and the token scope
of deadline batches.
"""

import collections
import typing

from django.db import models
from django.http import HttpRequest

from apps.api_token.scopes import ApiTokenScope
from apps.project.models import Deadline
from apps.track.models import MANAGE_CONTRACTS_PERM, ChangeBatch, ChangeBatchItem, Contract, Task, TimeEntry
from apps.track.permissions import CONTRACT_PERMISSION_MESSAGE
from apps.track.serializers import (
    ContractBatchCreateSerializer,
    ContractBatchRestoreSerializer,
    ContractBatchUpdateSerializer,
)
from apps.user.models import User

from .archivable import ArchivableChangeHandler
from .base import (
    NON_FIELD,
    Action,
    BatchApplyFailedError,
    BatchError,
    BuiltItem,
    FollowOnItem,
    ItemInput,
    register,
)
from .deadline import deadline_handler
from .dependents import Dependents, merge_dependents
from .resource import check_slugs

ENUM_FIELDS: dict[str, type[Contract.Kind] | type[Contract.Status]] = {"kind": Contract.Kind, "status": Contract.Status}


def _deadlines_label(count: int) -> str:
    return "1 deadline" if count == 1 else f"{count} deadlines"


class ContractChangeHandler(ArchivableChangeHandler):
    kind = ChangeBatch.Kind.CONTRACT
    model = Contract
    label = "contract"
    permission = MANAGE_CONTRACTS_PERM
    permission_message = CONTRACT_PERMISSION_MESSAGE
    write_scope = ApiTokenScope.CONTRACT_WRITE
    create_serializer_class = ContractBatchCreateSerializer
    update_serializer_class = ContractBatchUpdateSerializer
    restore_serializer_class = ContractBatchRestoreSerializer
    input_fields = {
        "name": "name",
        "project": "project",
        "description": "description",
        "totalEstimatedHours": "total_estimated_hours",
        "actualHours": "actual_hours",
        "slug": "slug",
        "kind": "kind",
        "status": "status",
        "startDate": "start_date",
        "endDate": "end_date",
        "isCatchAll": "is_catch_all",
        "scope": "scope",
        "outOfScope": "out_of_scope",
        "definitionOfDone": "definition_of_done",
        "clientExpectations": "client_expectations",
        "notes": "notes",
        "clientId": "client_id",
    }
    # The serializer checks these, and the batch sets the users on apply
    clean_exclude = ("project", "client_id", "created_by", "modified_by")
    client_id_used_message = "A contract with this client id already exists."
    context_keys = frozenset({"scope", "outOfScope", "definitionOfDone", "clientExpectations", "notes"})
    parent_field = "project"
    parent_label = "project"

    @typing.override
    def snapshot(self, instance: Contract) -> dict:
        return {
            "name": instance.name,
            "project": str(instance.project_id),
            "description": instance.description,
            "totalEstimatedHours": instance.total_estimated_hours,
            "actualHours": instance.actual_hours,
            "slug": instance.slug,
            "kind": Contract.Kind(instance.kind).name if instance.kind is not None else None,
            "status": Contract.Status(instance.status).name if instance.status is not None else None,
            "startDate": instance.start_date.isoformat() if instance.start_date is not None else None,
            "endDate": instance.end_date.isoformat() if instance.end_date is not None else None,
            "isCatchAll": instance.is_catch_all,
            "scope": instance.scope,
            "outOfScope": instance.out_of_scope,
            "definitionOfDone": instance.definition_of_done,
            "clientExpectations": instance.client_expectations,
            "notes": instance.notes,
            "isArchived": instance.is_archived,
            "clientId": instance.client_id,
        }

    @typing.override
    def snapshot_to_input(self, values: dict, keys: typing.Iterable[str]) -> dict:
        data = super().snapshot_to_input(values, keys)
        for field, enum in ENUM_FIELDS.items():
            if data.get(field) is not None:
                data[field] = enum[data[field]].value
        return data

    @typing.override
    def check_built(self, built: list[BuiltItem]) -> list[BatchError]:
        """
        No two contracts of a project have the same slug, and a contract moves only when none of its tasks has a
        repository of another project than the new one
        """
        errors = check_slugs(built, "project", "project", "Another contract of the project has this slug.")
        moves = self.moves(built)
        if not moves:
            return errors
        kept_repositories = (
            Task.objects.filter(contract__in=list(moves), repository__isnull=False)
            .order_by()
            .values_list("contract_id", "repository__project_id")
            .annotate(count=models.Count("pk"))
        )
        counts: collections.Counter[int] = collections.Counter()
        for contract_id, project_id, count in kept_repositories:
            if project_id != typing.cast("Contract", moves[contract_id].instance).project_id:
                counts[contract_id] += count
        for contract_id, count in counts.items():
            tasks, verb = ("1 task", "has") if count == 1 else (f"{count} tasks", "have")
            message = (
                f"{tasks} of the contract {verb} a repository of another project. Clear these repositories on the contract's"
                " page in Django admin first."
            )
            errors.append(BatchError(moves[contract_id].input.index, "project", [message]))
        return errors

    @typing.override
    def dependents(self, target_ids: list[int]) -> dict[int, list[Dependents]]:
        """
        The referencing rows, with the time entries of the contract's tasks among the time entries billed to it
        """
        time_entry_counts: collections.Counter[int] = collections.Counter()
        billed_elsewhere = TimeEntry.objects.exclude(task__contract=models.F("billed_contract"))
        for field, queryset in (("task__contract", TimeEntry.objects), ("billed_contract", billed_elsewhere)):
            rows = queryset.filter(**{f"{field}__in": target_ids}).order_by().values(field)
            time_entry_counts.update(dict(rows.annotate(count=models.Count("pk")).values_list(field, "count")))
        others = {
            contract_id: [item for item in items if item.model is not TimeEntry]
            for contract_id, items in super().dependents(target_ids).items()
        }
        return merge_dependents(
            others,
            {contract_id: [Dependents(TimeEntry, count)] for contract_id, count in time_entry_counts.items()},
        )

    @staticmethod
    def moves(built: list[BuiltItem]) -> dict[int, BuiltItem]:
        """
        The items that move a contract to another project, by contract id
        """
        return {
            item.instance.pk: item
            for item in built
            if item.before is not None and item.after is not None and item.before["project"] != item.after["project"]
        }

    @typing.override
    def plan_follow_ons(self, built: list[BuiltItem], request: HttpRequest) -> tuple[list[FollowOnItem], list[BatchError]]:
        """
        An update of each deadline of a moved contract, to the contract's new project
        """
        moves = self.moves(built)
        deadlines_by_contract: dict[int, list[Deadline]] = collections.defaultdict(list)
        for deadline in Deadline.objects.filter(contract__in=list(moves)).order_by("pk"):
            deadlines_by_contract[typing.cast("int", deadline.contract_id)].append(deadline)
        if not deadlines_by_contract:
            return [], []

        total = sum(len(deadlines) for deadlines in deadlines_by_contract.values())
        if total > ChangeBatch.MAX_FOLLOW_ON_ITEMS:
            return [], [
                BatchError(
                    None,
                    "items",
                    [
                        f"The moved contracts have {total} deadlines, which move with them. A batch can move at most"
                        f" {ChangeBatch.MAX_FOLLOW_ON_ITEMS} deadlines with its contracts.",
                    ],
                ),
            ]

        missing = None
        if not deadline_handler.has_permission(typing.cast("User", request.user)):
            missing = "the permission to manage deadlines"
        elif not deadline_handler.has_write_scope(request):
            missing = f"the {deadline_handler.write_scope.value} scope"
        follow_ons: list[FollowOnItem] = []
        errors: list[BatchError] = []
        for contract_id, item in moves.items():
            deadlines = deadlines_by_contract.get(contract_id, [])
            if not deadlines:
                continue
            if missing is not None:
                errors.append(
                    BatchError(
                        item.input.index,
                        "project",
                        [f"Moving the contract also moves its {_deadlines_label(len(deadlines))}. That needs {missing}."],
                    ),
                )
                continue
            assert item.after is not None
            for deadline in deadlines:
                before = deadline_handler.snapshot(deadline)
                follow_ons.append(
                    FollowOnItem(
                        caused_by_index=item.input.index,
                        kind=deadline_handler.kind,
                        action=Action.UPDATE,
                        target_id=deadline.pk,
                        before=before,
                        after={**before, "project": item.after["project"]},
                    ),
                )
        return follow_ons, errors

    @typing.override
    def apply_follow_ons(self, built: list[BuiltItem], follow_on_items: list[ChangeBatchItem], actor: User):
        """
        Lock the deadlines of the moved contracts and those of the follow-on items, in id order, after the contracts.
        The batch fails when the deadlines of a moved contract are not those of the follow-on items, or one of them
        changed since planning
        """
        moves = self.moves(built)
        recorded_ids = [typing.cast("int", item.target_id) for item in follow_on_items]
        deadlines = {
            deadline.pk: deadline
            for deadline in Deadline.objects.select_for_update(of=("self",))
            .filter(models.Q(pk__in=recorded_ids) | models.Q(contract__in=list(moves)))
            .order_by("pk")
        }

        errors: list[BatchError] = []
        for item in follow_on_items:
            assert item.before is not None
            deadline = deadlines.get(typing.cast("int", item.target_id))
            if deadline is None:
                errors.append(BatchError(item.index, "id", ["The deadline was deleted after the batch was planned."]))
            elif deadline_handler.is_stale(deadline, item.before):
                errors.append(BatchError(item.index, "id", ["The deadline changed after the batch was planned."]))
        recorded = set(recorded_ids)
        added_to = {
            typing.cast("int", deadline.contract_id)
            for deadline in deadlines.values()
            if deadline.contract_id in moves and deadline.pk not in recorded
        }
        errors.extend(
            BatchError(
                moves[contract_id].input.index,
                NON_FIELD,
                ["A deadline was added to the contract after the batch was planned."],
            )
            for contract_id in sorted(added_to)
        )
        if errors:
            raise BatchApplyFailedError(sorted(errors, key=lambda error: typing.cast("int", error.index)))

        moved: list[BuiltItem] = []
        for item in follow_on_items:
            assert item.after is not None
            deadline = deadlines[typing.cast("int", item.target_id)]
            deadline.project_id = int(item.after["project"])
            moved.append(
                BuiltItem(
                    input=ItemInput(index=item.index, action=Action.UPDATE, target_id=item.target_id),
                    instance=deadline,
                    before=item.before,
                    after=item.after,
                ),
            )
        # Saves the deadlines with a pending sync, and syncs them with Google Calendar after the commit
        deadline_handler.write(moved, follow_on_items, actor)


contract_handler = register(ContractChangeHandler())
