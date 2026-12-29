"""
Grouped sums of time entries (`timeEntryAggregates`).
"""

import dataclasses
import datetime
import typing

import strawberry
from django.db import models
from django.db.models.functions import Coalesce, ExtractIsoWeekDay, ExtractYear, TruncMonth, TruncWeek
from strawberry_django.filters import apply as apply_filters
from strawberry_django.ordering import Ordering
from strawberry_django.pagination import OffsetPaginationInput

from apps.api_token.scopes import ApiTokenScope, check_token_scopes
from main.graphql.limits import limit_error
from utils.strawberry.paginations import process_pagination

from .enums import TimeEntryAggregateGroupByEnum, TimeEntryAggregateOrderFieldEnum
from .filters import TimeEntryFilter
from .models import TimeEntry

if typing.TYPE_CHECKING:
    from main.graphql.context import Info

GroupBy = TimeEntryAggregateGroupByEnum
OrderField = TimeEntryAggregateOrderFieldEnum

MAX_DAYS = 731
MAX_GROUP_BY = 4
DEFAULT_LIMIT = 1000
MAX_LIMIT = 5000

# Dimension -> expression of its group key
GROUP_BY_EXPRESSIONS: dict[GroupBy, typing.Callable[[], models.Expression | models.F]] = {
    GroupBy.USER: lambda: models.F("user_id"),
    GroupBy.DEPARTMENT: lambda: models.F("user__department"),
    GroupBy.PROJECT: lambda: models.F("task__contract__project_id"),
    GroupBy.CONTRACT: lambda: models.F("task__contract_id"),
    GroupBy.BILLED_CONTRACT: lambda: Coalesce("billed_contract_id", "task__contract_id"),
    GroupBy.TASK: lambda: models.F("task_id"),
    GroupBy.CLIENT: lambda: models.F("task__contract__project__project_client_id"),
    GroupBy.DATE: lambda: models.F("date"),
    GroupBy.WEEK: lambda: TruncWeek("date", output_field=models.DateField()),
    GroupBy.MONTH: lambda: TruncMonth("date", output_field=models.DateField()),
    GroupBy.YEAR: lambda: ExtractYear("date"),
    GroupBy.WEEKDAY: lambda: ExtractIsoWeekDay("date"),
    GroupBy.TYPE: lambda: models.F("type"),
    GroupBy.STATUS: lambda: models.F("status"),
    GroupBy.IS_BILLABLE: lambda: models.F("is_billable"),
}

# Dimensions whose keys expose another resource's data: token requests need its scope to group by them
GROUP_BY_SCOPES: dict[GroupBy, ApiTokenScope] = {
    GroupBy.DEPARTMENT: ApiTokenScope.USER_READ,
    GroupBy.PROJECT: ApiTokenScope.PROJECT_READ,
    GroupBy.CONTRACT: ApiTokenScope.PROJECT_READ,
    GroupBy.BILLED_CONTRACT: ApiTokenScope.PROJECT_READ,
    GroupBy.CLIENT: ApiTokenScope.PROJECT_READ,
}


def key_alias(dimension: GroupBy) -> str:
    # Prefixed, so an alias never clashes with a model field name
    return f"key_{dimension.value}"


def _int_sum(expression) -> Coalesce:
    return Coalesce(models.Sum(expression), models.Value(0), output_field=models.IntegerField())


def metric_expressions() -> dict[str, models.Aggregate | Coalesce]:
    adjusted = Coalesce("duration", models.Value(0), output_field=models.IntegerField()) + Coalesce(
        "duration_adjustment",
        models.Value(0),
        output_field=models.IntegerField(),
    )
    return {
        "entry_count": models.Count("id"),
        "total_minutes": _int_sum("duration"),
        "adjusted_minutes": _int_sum(adjusted),
        "billable_minutes": Coalesce(
            models.Sum(adjusted, filter=models.Q(is_billable=True)),
            models.Value(0),
            output_field=models.IntegerField(),
        ),
        "empty_duration_count": models.Count(
            "id",
            filter=models.Q(duration__isnull=True) | models.Q(duration=0),
        ),
        "user_count": models.Count("user_id", distinct=True),
        "project_count": models.Count("task__contract__project_id", distinct=True),
        "day_count": models.Count("date", distinct=True),
        "first_date": models.Min("date"),
        "last_date": models.Max("date"),
    }


@strawberry.input
class TimeEntryAggregateOrderInput:
    field: TimeEntryAggregateOrderFieldEnum
    direction: Ordering = Ordering.ASC


@strawberry.input(description="Conditions on the totals of each group. Groups that fail any are left out.")
class TimeEntryAggregateHavingInput:
    total_minutes_gt: int | None = strawberry.UNSET
    total_minutes_lt: int | None = strawberry.UNSET
    entry_count_gt: int | None = strawberry.UNSET

    def as_q(self) -> models.Q:
        q = models.Q()
        for name, lookup in (
            ("total_minutes_gt", "total_minutes__gt"),
            ("total_minutes_lt", "total_minutes__lt"),
            ("entry_count_gt", "entry_count__gt"),
        ):
            value = getattr(self, name)
            if value is not None and value is not strawberry.UNSET:
                q &= models.Q(**{lookup: value})
        return q

    def matches(self, row: dict) -> bool:
        return all(
            value is None or value is strawberry.UNSET or check(row[metric], value)
            for metric, value, check in (
                ("total_minutes", self.total_minutes_gt, lambda a, b: a > b),
                ("total_minutes", self.total_minutes_lt, lambda a, b: a < b),
                ("entry_count", self.entry_count_gt, lambda a, b: a > b),
            )
        )


@dataclasses.dataclass
class AggregateResult:
    rows: list[dict]
    total_rows: int
    totals: dict
    limit: int
    offset: int


def validate_arguments(
    info: "Info",
    date_gte: datetime.date,
    date_lte: datetime.date,
    group_by: list[GroupBy],
) -> None:
    if (date_lte - date_gte).days + 1 > MAX_DAYS:
        raise limit_error(f"Date range can be at most {MAX_DAYS} days.", "date_range")
    if len(group_by) > MAX_GROUP_BY:
        raise limit_error(f"groupBy can have at most {MAX_GROUP_BY} dimensions.", "group_by")
    if len(set(group_by)) != len(group_by):
        raise limit_error("groupBy can't repeat a dimension.", "group_by")
    check_token_scopes(info, *(GROUP_BY_SCOPES[dimension] for dimension in group_by if dimension in GROUP_BY_SCOPES))


def order_by_expressions(group_by: list[GroupBy], order: list[TimeEntryAggregateOrderInput] | None) -> list:
    """
    The requested order, then every group key ascending, so offset pages are stable
    """
    expressions = []
    used: set[str] = set()
    for item in order or []:
        aliases = [key_alias(dimension) for dimension in group_by] if item.field == OrderField.KEYS else [item.field.value]
        for alias in aliases:
            if alias not in used:
                used.add(alias)
                expressions.append(item.direction.resolve(alias))
    expressions.extend(models.F(key_alias(d)).asc() for d in group_by if key_alias(d) not in used)
    return expressions


def aggregate_time_entries(
    info: "Info",
    queryset: models.QuerySet[TimeEntry],
    *,
    date_gte: datetime.date,
    date_lte: datetime.date,
    group_by: list[GroupBy],
    filters: TimeEntryFilter | None,
    having: TimeEntryAggregateHavingInput | None,
    order: list[TimeEntryAggregateOrderInput] | None,
    pagination: OffsetPaginationInput | None,
) -> AggregateResult:
    """
    Sync: run it with `sync_to_async`. The arguments must be validated with `validate_arguments` first.
    """
    if pagination is None or pagination is strawberry.UNSET:
        pagination = OffsetPaginationInput(offset=0, limit=DEFAULT_LIMIT)
    elif pagination.limit == -1:
        pagination = OffsetPaginationInput(offset=pagination.offset, limit=DEFAULT_LIMIT)
    pagination = process_pagination(pagination, max_limit=MAX_LIMIT)
    start, stop = pagination.offset, pagination.offset + pagination.limit

    queryset = queryset.filter(date__gte=date_gte, date__lte=date_lte)
    if filters is not None and filters is not strawberry.UNSET:
        queryset = apply_filters(filters, queryset, info, None)
    queryset = queryset.order_by()

    totals = queryset.aggregate(**metric_expressions())
    having_ = having if having is not None and having is not strawberry.UNSET else TimeEntryAggregateHavingInput()

    if not group_by:
        rows = [totals] if totals["entry_count"] and having_.matches(totals) else []
        return AggregateResult(
            rows=rows[start:stop],
            total_rows=len(rows),
            totals=totals,
            limit=pagination.limit,
            offset=pagination.offset,
        )

    grouped = (
        queryset.values(**{key_alias(dimension): GROUP_BY_EXPRESSIONS[dimension]() for dimension in group_by})
        .annotate(**metric_expressions())
        .filter(having_.as_q())
    )
    total_rows = grouped.count()
    rows = list(grouped.order_by(*order_by_expressions(group_by, order))[start:stop])
    return AggregateResult(
        rows=rows,
        total_rows=total_rows,
        totals=totals,
        limit=pagination.limit,
        offset=pagination.offset,
    )
