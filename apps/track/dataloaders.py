import dataclasses
import typing
from collections import defaultdict

from asgiref.sync import sync_to_async
from django.db import models
from django.db.models.functions import Coalesce
from django.utils.functional import cached_property
from strawberry.dataloader import DataLoader

from apps.common.dataloaders import load_model_objects

from .models import MANAGE_ALL_TIME_ENTRIES_PERM, ChangeBatch, ChangeBatchItem, Contract, ContractChange, Task

if typing.TYPE_CHECKING:
    from apps.user.models import User

    from .types import ChangeBatchItemType, ContractChangeType, ContractType, TaskType


def load_task(keys: list[int]) -> list["TaskType"]:
    return load_model_objects(Task, keys)  # type: ignore[reportReturnType]


def load_contract(keys: list[int]) -> list["ContractType"]:
    return load_model_objects(Contract, keys)  # type: ignore[reportReturnType]


def load_total_tasks_estimated_hours_by_contract(keys: list[int]) -> list[float]:
    task_qs = (
        Task.objects.filter(contract__in=keys)
        .order_by()
        .values("contract")
        .annotate(
            total_estimated_hours=Coalesce(models.Sum("estimated_hours"), 0.0, output_field=models.FloatField()),
        )
    )
    _map = {
        contract_id: total_estimated_hours
        for contract_id, total_estimated_hours in task_qs.values_list("contract", "total_estimated_hours")
    }
    return [_map.get(key, 0) for key in keys]


def load_change_batch_items(keys: list[int]) -> list[list["ChangeBatchItemType"]]:
    items_by_batch: dict[int, list[ChangeBatchItem]] = defaultdict(list)
    for item in ChangeBatchItem.objects.filter(batch__in=keys).order_by("batch", "index"):
        items_by_batch[item.batch_id].append(item)
    return [items_by_batch[key] for key in keys]  # type: ignore[reportReturnType]


def load_change_batch_item_count(keys: list[int]) -> list[int]:
    counts = dict(
        ChangeBatchItem.objects.filter(batch__in=keys)
        .order_by()
        .values("batch")
        .annotate(count=models.Count("id"))
        .values_list("batch", "count"),
    )
    return [counts.get(key, 0) for key in keys]


def load_restored_by_item_id(keys: list[int]) -> list[int | None]:
    """
    For each delete item, the restore item of an applied batch that re-created its record
    """
    restored_by = dict(
        ChangeBatchItem.objects.filter(restores_item__in=keys, batch__state=ChangeBatch.State.APPLIED)
        .order_by()
        .values_list("restores_item", "pk"),
    )
    return [restored_by.get(key) for key in keys]


def load_scoping_folder(keys: list[int]) -> list[str | None]:
    contracts = Contract.objects.filter(id__in=keys).select_related("project__project_client")
    _map = {contract.pk: contract.scoping_folder for contract in contracts}
    return [_map.get(key) for key in keys]


def load_contract_changes(keys: list[int]) -> list[list["ContractChangeType"]]:
    _map = defaultdict(list)
    for obj in ContractChange.objects.filter(models.Q(from_contract__in=keys) | models.Q(to_contract__in=keys)):
        for contract_id in (obj.from_contract_id, obj.to_contract_id):
            _map[contract_id].append(obj)
    return [_map.get(key, []) for key in keys]


def load_adjusted_hours(keys: list[int]) -> list[float | None]:
    def moved(field: str) -> dict[int, float]:
        rows = ContractChange.objects.filter(**{f"{field}__in": keys}).order_by().values(field)
        return dict(rows.annotate(total=models.Sum("hours")).values_list(field, "total"))

    moved_in, moved_out = moved("to_contract"), moved("from_contract")
    _map = {
        # Rounded, so that sums of floats don't show as 100.30000000000001
        pk: round(actual_hours + moved_in.get(pk, 0) - moved_out.get(pk, 0), 2)
        for pk, actual_hours in Contract.objects.filter(pk__in=keys, actual_hours__isnull=False).values_list(
            "pk",
            "actual_hours",
        )
    }
    return [_map.get(key) for key in keys]


def load_manages_time_entries(keys: list["User"]) -> list[bool]:
    return [user.is_superuser or user.has_perm(MANAGE_ALL_TIME_ENTRIES_PERM) for user in keys]


@dataclasses.dataclass
class ProjectHours:
    """
    Hours of a project's open contracts. Proposed and lost contracts aren't signed, and catch-all ones have no agreed
    hours. The sums are None when no contract has actual hours
    """

    actual: float | None = None
    adjusted: float | None = None
    contracts_without_hours: int = 0


def load_project_hours(keys: list[int]) -> list[ProjectHours]:
    contracts = list(
        Contract.objects.filter(project__in=keys, is_archived=False, is_catch_all=False)
        .exclude(status__in=(Contract.Status.PROPOSED, Contract.Status.LOST))
        .values_list("pk", "project", "actual_hours"),
    )
    adjusted_hours = load_adjusted_hours([pk for pk, _, _ in contracts])
    _map: dict[int, ProjectHours] = defaultdict(ProjectHours)
    for (_, project_id, actual), adjusted in zip(contracts, adjusted_hours, strict=True):
        hours = _map[project_id]
        if actual is None or adjusted is None:
            hours.contracts_without_hours += 1
            continue
        hours.actual = round((hours.actual or 0) + actual, 2)
        hours.adjusted = round((hours.adjusted or 0) + adjusted, 2)
    return [_map[key] for key in keys]


class TrackDataLoader:
    @cached_property
    def load_task(self):
        return DataLoader(load_fn=sync_to_async(load_task))

    @cached_property
    def load_contract(self):
        return DataLoader(load_fn=sync_to_async(load_contract))

    @cached_property
    def load_total_tasks_estimated_hours_by_contract(self):
        return DataLoader(load_fn=sync_to_async(load_total_tasks_estimated_hours_by_contract))

    @cached_property
    def load_change_batch_items(self):
        return DataLoader(load_fn=sync_to_async(load_change_batch_items))

    @cached_property
    def load_change_batch_item_count(self):
        return DataLoader(load_fn=sync_to_async(load_change_batch_item_count))

    @cached_property
    def load_restored_by_item_id(self):
        return DataLoader(load_fn=sync_to_async(load_restored_by_item_id))

    @cached_property
    def load_scoping_folder(self):
        return DataLoader(load_fn=sync_to_async(load_scoping_folder))

    @cached_property
    def load_contract_changes(self):
        return DataLoader(load_fn=sync_to_async(load_contract_changes))

    @cached_property
    def load_adjusted_hours(self):
        return DataLoader(load_fn=sync_to_async(load_adjusted_hours))

    @cached_property
    def load_project_hours(self):
        return DataLoader(load_fn=sync_to_async(load_project_hours))

    @cached_property
    def load_manages_time_entries(self):
        return DataLoader(load_fn=sync_to_async(load_manages_time_entries))
