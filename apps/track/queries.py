import datetime
import typing

import strawberry
import strawberry_django
from asgiref.sync import sync_to_async
from django.db.models import IntegerField, Sum, Value
from django.db.models.functions import Coalesce
from graphql import GraphQLError
from strawberry_django.pagination import OffsetPaginationInput

from apps.api_token.scopes import ApiTokenScope, field_scope
from main.graphql.context import Info
from utils.strawberry.paginations import CountList, get_count_list, pagination_field

from . import aggregates
from .aggregates import TimeEntryAggregateHavingInput, TimeEntryAggregateOrderInput
from .change_batches import managed_kinds
from .enums import TimeEntryAggregateGroupByEnum
from .filters import ChangeBatchFilter, ChangeBatchItemFilter, ContractFilter, TaskFilter, TimeEntryFilter
from .models import ChangeBatch, ChangeBatchItem, TimeEntry
from .orders import ChangeBatchItemOrder, ChangeBatchOrder, ContractOrder, TaskOrder, TimeEntryOrder
from .permissions import change_batch_managers_only, time_entry_managers_only, time_entry_viewers_only
from .types import (
    ChangeBatchItemType,
    ChangeBatchType,
    ContractType,
    DailySummaryType,
    TaskType,
    TimeEntryAggregateListType,
    TimeEntryAggregateRowType,
    TimeEntryType,
)

DAILY_SUMMARY_MAX_DAYS = 366
TIME_ENTRIES_MAX_PAGINATION_LIMIT = 1000

if typing.TYPE_CHECKING:
    from apps.user.models import User


@strawberry.type
class PrivateQuery:
    # Paginated ----------------------------
    contracts: CountList[ContractType] = pagination_field(
        pagination=True,
        filters=ContractFilter,
        order=ContractOrder,
        metadata=field_scope(ApiTokenScope.PROJECT_READ),
    )

    tasks: CountList[TaskType] = pagination_field(
        pagination=True,
        filters=TaskFilter,
        order=TaskOrder,
        metadata=field_scope(ApiTokenScope.PROJECT_READ),
    )

    time_entries: CountList[TimeEntryType] = pagination_field(
        pagination=True,
        filters=TimeEntryFilter,
        order=TimeEntryOrder,
        max_limit=TIME_ENTRIES_MAX_PAGINATION_LIMIT,
        description=(
            "Time entries of all users. Superusers and users who can manage all time entries only."
            f" Returns at most {TIME_ENTRIES_MAX_PAGINATION_LIMIT} entries per page."
        ),
        extensions=[time_entry_managers_only()],
        metadata=field_scope(ApiTokenScope.TIME_ENTRY_READ),
    )

    @strawberry_django.field(
        description=(
            "Change batches of all users, of the kinds the user can manage. Superusers see every kind."
            " Only users who can manage at least one kind."
        ),
        extensions=[change_batch_managers_only()],
        metadata=field_scope(ApiTokenScope.CHANGE_AUDIT_READ),
    )
    async def change_batches(
        self,
        info: Info,
        filters: ChangeBatchFilter | None = strawberry.UNSET,
        order: ChangeBatchOrder | None = strawberry.UNSET,
        pagination: OffsetPaginationInput | None = strawberry.UNSET,
    ) -> CountList[ChangeBatchType]:
        kinds = await sync_to_async(managed_kinds)(typing.cast("User", info.context.request.user))
        queryset = ChangeBatch.objects.filter(kind__in=kinds)
        return get_count_list(ChangeBatchType, queryset, info, filters=filters, order=order, pagination=pagination)

    @strawberry_django.field(
        description=(
            "Items of the change batches of all users, of the kinds the user can manage, by the item's own kind:"
            " a follow-on item can be of another kind than its batch. Superusers see every kind."
            " Only users who can manage at least one kind."
        ),
        extensions=[change_batch_managers_only()],
        metadata=field_scope(ApiTokenScope.CHANGE_AUDIT_READ),
    )
    async def change_batch_items(
        self,
        info: Info,
        filters: ChangeBatchItemFilter | None = strawberry.UNSET,
        order: ChangeBatchItemOrder | None = strawberry.UNSET,
        pagination: OffsetPaginationInput | None = strawberry.UNSET,
    ) -> CountList[ChangeBatchItemType]:
        kinds = await sync_to_async(managed_kinds)(typing.cast("User", info.context.request.user))
        queryset = ChangeBatchItem.objects.filter(kind__in=kinds)
        return get_count_list(ChangeBatchItemType, queryset, info, filters=filters, order=order, pagination=pagination)

    @strawberry_django.field(
        description=(
            "Sums of the time entries of all users, grouped by up to"
            f" {aggregates.MAX_GROUP_BY} dimensions. Superusers and users who can view or manage all time entries"
            f" only. dateGte..dateLte covers at most {aggregates.MAX_DAYS} days. Returns at most {aggregates.MAX_LIMIT}"
            f" rows per page ({aggregates.DEFAULT_LIMIT} without pagination)."
        ),
        extensions=[time_entry_viewers_only()],
        metadata=field_scope(ApiTokenScope.TIME_ENTRY_READ),
    )
    async def time_entry_aggregates(
        self,
        info: Info,
        date_gte: datetime.date,
        date_lte: datetime.date,
        group_by: list[TimeEntryAggregateGroupByEnum],
        filters: TimeEntryFilter | None = None,
        having: TimeEntryAggregateHavingInput | None = None,
        order: typing.Annotated[
            list[TimeEntryAggregateOrderInput] | None,
            strawberry.argument(description="Applied in order, then the group keys ascending"),
        ] = None,
        pagination: OffsetPaginationInput | None = None,
    ) -> TimeEntryAggregateListType:
        aggregates.validate_arguments(info, date_gte, date_lte, group_by)
        result = await sync_to_async(aggregates.aggregate_time_entries)(
            info,
            TimeEntry.objects.all(),
            date_gte=date_gte,
            date_lte=date_lte,
            group_by=group_by,
            filters=filters,
            having=having,
            order=order,
            pagination=pagination,
        )
        return TimeEntryAggregateListType(
            limit=result.limit,
            offset=result.offset,
            total_rows=result.total_rows,
            rows=[TimeEntryAggregateRowType.from_row(row) for row in result.rows],
            totals=TimeEntryAggregateRowType.from_row(result.totals),
        )

    # Unbounded ----------------------------
    @strawberry_django.field(description="Return all UnArchived contracts", metadata=field_scope(ApiTokenScope.PROJECT_READ))
    async def all_active_contracts(self, info: Info) -> list[ContractType]:
        qs = ContractType.get_queryset(None, None, info).filter(is_archived=False).order_by("-id")
        return [contract async for contract in qs]

    @strawberry_django.field(description="Return all UnArchived tasks", metadata=field_scope(ApiTokenScope.PROJECT_READ))
    async def all_active_tasks(self, info: Info) -> list[TaskType]:
        qs = TaskType.get_queryset(None, None, info).filter(is_archived=False, contract__is_archived=False).order_by("-id")
        return [task async for task in qs]

    @strawberry_django.field(metadata=field_scope(ApiTokenScope.MY_TIME_ENTRY_READ))
    async def my_time_entries(self, info: Info, date: datetime.date) -> list[TimeEntryType]:
        qs = (
            TimeEntryType.get_queryset(None, None, info)
            .filter(
                date=date,
                user=info.context.request.user,
            )
            .order_by("-id")
        )
        return [time_entry async for time_entry in qs]

    @strawberry_django.field(
        description=(
            "Return total minutes and target minutes per day for the user within the given date range"
            f" (at most {DAILY_SUMMARY_MAX_DAYS} days)."
        ),
        metadata=field_scope(ApiTokenScope.MY_TIME_ENTRY_READ, ApiTokenScope.JOURNAL_READ),
    )
    async def daily_summary(
        self,
        info: Info,
        date_gte: datetime.date,
        date_lte: datetime.date,
    ) -> list[DailySummaryType]:
        from apps.common.models import Event
        from apps.journal.models import Journal

        from .models import TimeEntry

        if (date_lte - date_gte).days + 1 > DAILY_SUMMARY_MAX_DAYS:
            raise GraphQLError(f"Date range can be at most {DAILY_SUMMARY_MAX_DAYS} days.")

        # Recorded minutes per date
        qs = (
            TimeEntry.objects.filter(
                user=info.context.request.user,
                date__gte=date_gte,
                date__lte=date_lte,
            )
            .values("date")
            .annotate(total_minutes=Coalesce(Sum("duration"), Value(0), output_field=IntegerField()))
            .order_by("date")
        )
        recorded_map: dict[datetime.date, int] = {}
        async for row in qs:
            recorded_map[row["date"]] = row["total_minutes"]

        # Holiday / non-working event dates (cached)
        non_working_dates = set(await Event.aget_relative_event_dates())

        # User journal entries (leave + wfh) in range
        journal_qs = Journal.objects.filter(
            user=info.context.request.user,
            date__gte=date_gte,
            date__lte=date_lte,
        ).values("date", "leave_type", "wfh_type")
        journal_map: dict[datetime.date, dict] = {}
        async for row in journal_qs:
            journal_map[row["date"]] = row

        # Build one entry per day in the range
        result: list[DailySummaryType] = []

        total_days = (date_lte - date_gte).days + 1
        for offset in range(total_days):
            date = date_gte + datetime.timedelta(days=offset)
            journal = journal_map.get(date, {})
            leave_type = journal.get("leave_type")
            wfh_type = journal.get("wfh_type")
            is_weekend = Event.is_weekend(date)
            is_holiday = not is_weekend and date in non_working_dates

            if is_weekend or is_holiday or leave_type == Journal.LeaveType.FULL:
                target = 0
            elif leave_type in (Journal.LeaveType.FIRST_HALF, Journal.LeaveType.SECOND_HALF):
                target = int(3.5 * 60)
            else:
                target = 7 * 60

            result.append(
                DailySummaryType(
                    date=date,
                    total_minutes=recorded_map.get(date, 0),
                    target_minutes=target,
                    is_holiday=is_holiday,
                    leave_type=leave_type,
                    wfh_type=wfh_type,
                ),
            )
        return result

    # Single ----------------------------
    @strawberry_django.field(metadata=field_scope(ApiTokenScope.PROJECT_READ))
    async def contract(self, info: Info, pk: strawberry.ID) -> ContractType | None:
        return await ContractType.get_queryset(None, None, info).filter(pk=pk).afirst()

    @strawberry_django.field(metadata=field_scope(ApiTokenScope.PROJECT_READ))
    async def task(self, info: Info, pk: strawberry.ID) -> TaskType | None:
        return await TaskType.get_queryset(None, None, info).filter(pk=pk).afirst()
