"""
Rows that reference other rows: reverse foreign keys, reverse one-to-one and many-to-many relations, whatever their
`on_delete`. A batch can't delete a row while any of them exists.
"""

import collections
import dataclasses
import typing

from django.db import models
from django.db.models.fields.reverse_related import ForeignObjectRel


@dataclasses.dataclass(frozen=True)
class Dependents:
    """
    Number of rows of one model that reference a target
    """

    model: type[models.Model]
    count: int

    @typing.override
    def __str__(self) -> str:
        meta = self.model._meta
        name = meta.verbose_name if self.count == 1 else meta.verbose_name_plural
        return f"{self.count} {name}"


def reverse_relations(model: type[models.Model]) -> list[ForeignObjectRel]:
    """
    Relations of other models that point to `model`, hidden ones (`related_name="+"`) included. Foreign keys of the
    tables behind many-to-many fields are left out: the many-to-many relation itself counts those rows
    """
    return [
        field
        for field in model._meta.get_fields(include_hidden=True)
        if isinstance(field, ForeignObjectRel)
        and (field.many_to_many or not typing.cast("type[models.Model]", field.related_model)._meta.auto_created)
    ]


def _counts(relation: ForeignObjectRel, ids: list[int]) -> tuple[type[models.Model], dict[int, int]]:
    """
    Model of the referencing rows, and the number of rows that reference each target id
    """
    related_model = typing.cast("type[models.Model]", relation.related_model)
    if relation.many_to_many:
        field = typing.cast("models.ManyToManyField", relation.field)
        queryset = typing.cast("type[models.Model]", field.remote_field.through)._base_manager
        lookup = field.m2m_reverse_field_name()
    else:
        queryset = related_model._base_manager
        lookup = relation.field.name
    rows = (
        queryset.filter(**{f"{lookup}__pk__in": ids})
        .order_by()
        .values(lookup)
        .annotate(count=models.Count("pk"))
        .values_list(lookup, "count")
    )
    return related_model, dict(rows)


def count_dependents(model: type[models.Model], ids: typing.Iterable[int]) -> dict[int, list[Dependents]]:
    """
    For each target id that other rows reference, the number of referencing rows of each model. Counts of two
    relations from the same model add up
    """
    ids = sorted(set(ids))
    if not ids:
        return {}
    counts: dict[int, dict[type[models.Model], int]] = collections.defaultdict(dict)
    for relation in reverse_relations(model):
        related_model, by_id = _counts(relation, ids)
        for target_id, count in by_id.items():
            counts[target_id][related_model] = counts[target_id].get(related_model, 0) + count
    return {
        target_id: [Dependents(related_model, count) for related_model, count in by_model.items()]
        for target_id, by_model in counts.items()
    }


def merge_dependents(*results: dict[int, list[Dependents]]) -> dict[int, list[Dependents]]:
    merged: dict[int, list[Dependents]] = collections.defaultdict(list)
    for result in results:
        for target_id, dependents in result.items():
            merged[target_id].extend(dependents)
    return dict(merged)
