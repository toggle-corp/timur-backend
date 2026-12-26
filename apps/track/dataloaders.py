import typing
from collections import defaultdict

from asgiref.sync import sync_to_async
from django.db import models
from django.db.models.functions import Coalesce
from django.utils.functional import cached_property
from strawberry.dataloader import DataLoader

from apps.common.dataloaders import load_model_objects

from .models import ChangeBatch, ChangeBatchItem, Contract, ContractChange, Task

if typing.TYPE_CHECKING:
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
    for obj in ContractChange.objects.filter(contract__in=keys):
        _map[obj.contract_id].append(obj)
    return [_map.get(key, []) for key in keys]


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
