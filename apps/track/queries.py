import datetime

import strawberry
import strawberry_django
from django.db.models import IntegerField, Sum, Value
from django.db.models.functions import Coalesce
from graphql import GraphQLError
from strawberry_django.filters import apply as apply_filters
from strawberry_django.permissions import IsSuperuser

from apps.api_token.scopes import ApiTokenScope, field_scope
from main.graphql.context import Info
from utils.strawberry.paginations import CountList, pagination_field

# from .models import TimeEntry
# from .enums import TimeEntryDateFilterEnum
from .filters import ContractFilter, TaskFilter, TimeEntryBatchFilter, TimeEntryBatchItemFilter, TimeEntryFilter
from .orders import ContractOrder, TaskOrder, TimeEntryBatchItemOrder, TimeEntryBatchOrder, TimeEntryOrder
from .permissions import time_entry_managers_only
from .types import (
    ContractType,
    DailySummaryType,
    TaskType,
    TimeEntryBatchItemType,
    TimeEntryBatchType,
    TimeEntryType,
)

# from django.db import models


# TODO: Remove
# async def custom_time_entries_filters_apply(
#     queryset: models.QuerySet[TimeEntry],
#     date_gte: TimeEntryDateFilterEnum | None,
#     date_lte: TimeEntryDateFilterEnum | None,
# ) -> models.QuerySet:
#     if date_gte:
#         date_gte_value = await TimeEntryDateFilterEnum.resolve_value(date_gte)
#         queryset = queryset.filter(date__gte=date_gte_value)
#     if date_lte:
#         date_lte_value = await TimeEntryDateFilterEnum.resolve_value(date_lte)
#         queryset = queryset.filter(date__lte=date_lte_value)
#     return queryset


DAILY_SUMMARY_MAX_DAYS = 366


def superuser_only() -> IsSuperuser:
    return IsSuperuser(message="Only superusers can access this", use_directives=False, fail_silently=False)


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
        description="Time entries of all users. Superusers and users who can manage all time entries only.",
        extensions=[time_entry_managers_only()],
        metadata=field_scope(ApiTokenScope.ALL_TIME_ENTRY_READ),
    )

    time_entry_batches: CountList[TimeEntryBatchType] = pagination_field(
        pagination=True,
        filters=TimeEntryBatchFilter,
        order=TimeEntryBatchOrder,
        description="Bulk time entry batches of all users. Superusers and users who can manage all time entries only.",
        extensions=[time_entry_managers_only()],
        metadata=field_scope(ApiTokenScope.TIME_ENTRY_AUDIT_READ),
    )

    time_entry_batch_items: CountList[TimeEntryBatchItemType] = pagination_field(
        pagination=True,
        filters=TimeEntryBatchItemFilter,
        order=TimeEntryBatchItemOrder,
        description="Items of the bulk time entry batches of all users. Superusers and users who can manage all"
        " time entries only.",
        extensions=[time_entry_managers_only()],
        metadata=field_scope(ApiTokenScope.TIME_ENTRY_AUDIT_READ),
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

    @strawberry_django.field(metadata=field_scope(ApiTokenScope.TIME_ENTRY_READ))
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
        description="Time entries of all users. Superusers and users who can manage all time entries only.",
        extensions=[time_entry_managers_only()],
        metadata=field_scope(ApiTokenScope.ALL_TIME_ENTRY_READ),
    )
    async def all_time_entries(
        self,
        info: Info,
        filters: TimeEntryFilter,
        # date_gte: TimeEntryDateFilterEnum | None = None,  # type: ignore[reportInvalidTypeForm]
        # date_lte: TimeEntryDateFilterEnum | None = None,  # type: ignore[reportInvalidTypeForm]
    ) -> list[TimeEntryType]:
        queryset = TimeEntryType.get_queryset(None, None, info)
        queryset = apply_filters(filters, queryset, info, None)
        # queryset = await custom_time_entries_filters_apply(queryset, date_gte, date_lte)
        count = await queryset.acount()
        if count > 3000:  # TODO: Is this fine?
            raise GraphQLError(f"Try using filters. To much data to return (Row count: {count})")
        return [time_entry async for time_entry in queryset]

    @strawberry_django.field(
        description=(
            "Return total minutes and target minutes per day for the user within the given date range"
            f" (at most {DAILY_SUMMARY_MAX_DAYS} days)."
        ),
        metadata=field_scope(ApiTokenScope.TIME_ENTRY_READ, ApiTokenScope.JOURNAL_READ),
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
