import datetime
import typing

import strawberry
import strawberry_django
from django.db import models

from apps.api_token.scopes import ApiTokenScope, ScopeTag, type_scope
from apps.common.types import ClientIdMixin, UserResourceTypeMixin
from apps.journal.enums import JournalLeaveTypeEnum, JournalWorkFromHomeTypeEnum
from apps.project.types import ProjectType
from apps.user.types import UserType
from main.graphql.context import Info
from utils.common import get_queryset_for_model
from utils.strawberry.enums import enum_display_field, enum_field
from utils.strawberry.types import GenericScalar, TimeDuration, string_field

from .enums import TimeEntryBatchStateEnum
from .models import Contract, Task, TimeEntry, TimeEntryBatch, TimeEntryBatchItem


@type_scope(ApiTokenScope.MY_TIME_ENTRY_READ)
@strawberry.type
class DailySummaryType:
    date: datetime.date
    total_minutes: int
    target_minutes: int
    is_holiday: bool
    leave_type: JournalLeaveTypeEnum | None  # type: ignore[reportInvalidTypeForm]
    wfh_type: JournalWorkFromHomeTypeEnum | None  # type: ignore[reportInvalidTypeForm]

    @strawberry.field
    def id(self) -> strawberry.ID:
        return strawberry.ID(self.date.isoformat())


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(Contract)
class ContractType(UserResourceTypeMixin):
    id: strawberry.ID
    project_id: strawberry.ID
    total_estimated_hours: strawberry.auto
    is_archived: strawberry.auto

    name = string_field(Contract.name)
    description = string_field(Contract.description)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(Contract, queryset)

    @strawberry_django.field
    async def project(self, root: Contract, info: Info) -> ProjectType:
        return await info.context.dl.project.load_project.load(root.project_id)

    @strawberry_django.field(description="Sum of all task's estimated hours under this contract")
    async def total_tasks_estimated_hours(self, root: Contract, info: Info) -> float:
        return await info.context.dl.track.load_total_tasks_estimated_hours_by_contract.load(root.pk)


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(Task)
class TaskType(UserResourceTypeMixin):
    id: strawberry.ID
    estimated_hours: strawberry.auto
    is_archived: strawberry.auto
    contract_id: strawberry.ID

    name = string_field(Task.name)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(Task, queryset)

    @strawberry_django.field
    async def contract(self, root: Task, info: Info) -> ContractType:
        return await info.context.dl.track.load_contract.load(root.contract_id)


# FIXME: Do not extend ClientIdMixin later and define client_id as strawberry.auto
@type_scope(ApiTokenScope.MY_TIME_ENTRY_READ)
@strawberry_django.type(TimeEntry)
class TimeEntryType(ClientIdMixin):
    id: strawberry.ID
    date: strawberry.auto
    user_id: strawberry.ID
    task_id: strawberry.ID
    start_time: strawberry.auto
    created_at: strawberry.auto
    duration: TimeDuration | None

    status = enum_field(TimeEntry.status)
    status_display = enum_display_field(TimeEntry.status)

    type = enum_field(TimeEntry.type)
    type_display = enum_display_field(TimeEntry.type)
    description = string_field(TimeEntry.description)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(TimeEntry, queryset)

    @strawberry_django.field
    async def user(self, root: TimeEntry, info: Info) -> UserType:
        return await info.context.dl.user.load_user.load(root.user_id)

    @strawberry_django.field
    async def task(self, root: TimeEntry, info: Info) -> TaskType:
        return await info.context.dl.track.load_task.load(root.task_id)


# Batch types are tagged NO_SCOPE: they are only reachable through the batch mutations (time_entry:write),
# `timeEntryBatches` and `timeEntryBatchItems` (time_entry_audit:read), which carry the scopes.


@type_scope(ScopeTag.NO_SCOPE)
@strawberry.type
class TimeEntryBatchErrorType:
    index: int | None = strawberry.field(description="Position of the item in the batch. Empty for batch errors.")
    field: str
    messages: list[str]


@type_scope(ScopeTag.NO_SCOPE)
@strawberry.type
class TimeEntryBatchCreatedEntryType:
    client_id: str
    id: strawberry.ID


@type_scope(ScopeTag.NO_SCOPE)
@strawberry_django.type(TimeEntryBatchItem)
class TimeEntryBatchItemType:
    id: strawberry.ID
    batch_id: strawberry.ID
    index: int
    time_entry_id: strawberry.ID | None
    user_id: strawberry.ID
    before: GenericScalar | None  # type: ignore[reportInvalidTypeForm]
    after: GenericScalar | None  # type: ignore[reportInvalidTypeForm]

    action = enum_field(TimeEntryBatchItem.action)
    action_display = enum_display_field(TimeEntryBatchItem.action)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(TimeEntryBatchItem, queryset)

    @strawberry_django.field(description="Owner of the time entry")
    async def user(self, root: TimeEntryBatchItem, info: Info) -> UserType:
        return await info.context.dl.user.load_user.load(root.user_id)


@type_scope(ScopeTag.NO_SCOPE)
@strawberry_django.type(TimeEntryBatch)
class TimeEntryBatchType:
    id: strawberry.ID
    actor_id: strawberry.ID
    api_token_id: strawberry.ID | None
    ip_address: str | None
    applied_api_token_id: strawberry.ID | None
    applied_ip: str | None
    created_at: strawberry.auto
    applied_at: strawberry.auto

    auth_method = enum_field(TimeEntryBatch.auth_method)
    auth_method_display = enum_display_field(TimeEntryBatch.auth_method)
    applied_auth_method = enum_field(TimeEntryBatch.applied_auth_method)
    applied_auth_method_display = enum_display_field(TimeEntryBatch.applied_auth_method)
    api_token_name = string_field(TimeEntryBatch.api_token_name)
    applied_api_token_name = string_field(TimeEntryBatch.applied_api_token_name)
    reason = string_field(TimeEntryBatch.reason)
    client_label = string_field(TimeEntryBatch.client_label)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(TimeEntryBatch, queryset)

    @strawberry_django.field(description="A planned batch past its expiry is shown as EXPIRED")
    def state(self, root: TimeEntryBatch) -> TimeEntryBatchStateEnum:  # type: ignore[reportInvalidTypeForm]
        return root.get_state()

    @strawberry_django.field
    def expires_at(self, root: TimeEntryBatch) -> datetime.datetime:
        return root.expires_at

    @strawberry_django.field(description="Errors that failed the apply")
    def failure(self, root: TimeEntryBatch) -> list[TimeEntryBatchErrorType] | None:
        if root.failure is None:
            return None
        return [TimeEntryBatchErrorType(**error) for error in root.failure]

    @strawberry_django.field(description="User who planned the batch")
    async def actor(self, root: TimeEntryBatch, info: Info) -> UserType:
        return await info.context.dl.user.load_user.load(root.actor_id)

    @strawberry_django.field(description="Number of items in the batch")
    async def item_count(self, root: TimeEntryBatch, info: Info) -> int:
        return await info.context.dl.track.load_time_entry_batch_item_count.load(root.pk)


@type_scope(ScopeTag.NO_SCOPE)
@strawberry_django.type(TimeEntryBatch, description="A batch with all its items, returned by the batch mutations")
class TimeEntryBatchWithItemsType(TimeEntryBatchType):
    @strawberry_django.field(description=f"All items of the batch (at most {TimeEntryBatch.MAX_ITEMS})")
    async def items(self, root: TimeEntryBatch, info: Info) -> list[TimeEntryBatchItemType]:
        return await info.context.dl.track.load_time_entry_batch_items.load(root.pk)

    @strawberry_django.field(description="Ids of the entries created by an applied batch, by client id")
    async def created_entries(self, root: TimeEntryBatch, info: Info) -> list[TimeEntryBatchCreatedEntryType]:
        items = typing.cast(
            "list[TimeEntryBatchItem]",
            await info.context.dl.track.load_time_entry_batch_items.load(root.pk),
        )
        return [
            TimeEntryBatchCreatedEntryType(client_id=item.after["clientId"], id=strawberry.ID(str(item.time_entry_id)))
            for item in items
            if item.action == TimeEntryBatchItem.Action.CREATE and item.time_entry_id is not None and item.after
        ]


@type_scope(ScopeTag.NO_SCOPE)
@strawberry.type
class TimeEntryBatchMutationResponseType:
    ok: bool = True
    errors: list[TimeEntryBatchErrorType] = strawberry.field(default_factory=list)
    result: TimeEntryBatchWithItemsType | None = None
