import datetime
import typing

import strawberry
import strawberry_django
from django.db import models

from apps.api_token.scopes import ApiTokenScope, ScopeTag, field_scope, has_token_scope, type_scope
from apps.common.types import ClientIdMixin, UserResourceTypeMixin
from apps.journal.enums import JournalLeaveTypeEnum, JournalWorkFromHomeTypeEnum
from apps.project.types import ClientType, ProjectType
from apps.user.enums import UserDepartmentTypeEnum
from apps.user.models import User
from apps.user.types import UserType
from main.graphql.context import Info
from utils.common import get_queryset_for_model
from utils.strawberry.enums import enum_display_field, enum_field
from utils.strawberry.types import GenericScalar, TimeDuration, string_field

from .change_batches import get_handler
from .enums import ChangeBatchStateEnum, TimeEntryStatusEnum, TimeEntryTypeEnum
from .models import ChangeBatch, ChangeBatchItem, Contract, ContractChange, Task, TimeEntry

CONTEXT = field_scope(ApiTokenScope.CONTEXT_READ)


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
@strawberry_django.type(ContractChange)
class ContractChangeType(UserResourceTypeMixin):
    id: strawberry.ID
    from_contract_id: strawberry.ID | None
    to_contract_id: strawberry.ID | None
    date: strawberry.auto
    hours: strawberry.auto

    description = string_field(ContractChange.description)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(ContractChange, queryset)


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(Contract)
class ContractType(UserResourceTypeMixin):
    id: strawberry.ID
    project_id: strawberry.ID
    total_estimated_hours: strawberry.auto
    is_archived: strawberry.auto
    client_id: strawberry.ID
    start_date: strawberry.auto
    end_date: strawberry.auto
    actual_hours: float | None = strawberry_django.field(
        description="Hours in the signed contract, not the hours worked",
    )
    is_catch_all: strawberry.auto

    name = string_field(Contract.name)
    description = string_field(Contract.description)
    slug = string_field(Contract.slug)
    kind = enum_field(Contract.kind)
    kind_display = enum_display_field(Contract.kind)
    status = enum_field(Contract.status)
    status_display = enum_display_field(Contract.status)

    scope = string_field(Contract.scope, metadata=CONTEXT)
    out_of_scope = string_field(Contract.out_of_scope, metadata=CONTEXT)
    definition_of_done = string_field(Contract.definition_of_done, metadata=CONTEXT)
    client_expectations = string_field(Contract.client_expectations, metadata=CONTEXT)
    notes = string_field(Contract.notes, metadata=CONTEXT)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(Contract, queryset)

    @strawberry_django.field
    async def project(self, root: Contract, info: Info) -> ProjectType:
        return await info.context.dl.project.load_project.load(root.project_id)

    @strawberry_django.field(description="Sum of all task's estimated hours under this contract")
    async def total_tasks_estimated_hours(self, root: Contract, info: Info) -> float:
        return await info.context.dl.track.load_total_tasks_estimated_hours_by_contract.load(root.pk)

    @strawberry_django.field(
        description="<client>/<project>/<contract> in the scoping repository; null until all three have a slug",
    )
    async def scoping_folder(self, root: Contract, info: Info) -> str | None:
        return await info.context.dl.track.load_scoping_folder.load(root.pk)

    @strawberry_django.field(
        description="Actual hours, plus the hours moved in, minus the hours moved out; null without actual hours",
    )
    async def adjusted_hours(self, root: Contract, info: Info) -> float | None:
        return await info.context.dl.track.load_adjusted_hours.load(root.pk)

    @strawberry_django.field(description="Hours moved in or out of the contract, oldest first")
    async def changes(self, root: Contract, info: Info) -> list[ContractChangeType]:
        return await info.context.dl.track.load_contract_changes.load(root.pk)


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(Task)
class TaskType(UserResourceTypeMixin):
    id: strawberry.ID
    estimated_hours: strawberry.auto
    is_archived: strawberry.auto
    contract_id: strawberry.ID
    client_id: strawberry.ID
    repository_id: strawberry.ID | None

    name = string_field(Task.name)
    epic_code = string_field(Task.epic_code)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(Task, queryset)

    @strawberry_django.field
    async def contract(self, root: Task, info: Info) -> ContractType:
        return await info.context.dl.track.load_contract.load(root.contract_id)


@type_scope(ApiTokenScope.TIME_ENTRY_READ)
@strawberry_django.type(TimeEntry)
class TimeEntryBillingType:
    is_billable: strawberry.auto
    duration_adjustment: TimeDuration | None = strawberry_django.field(
        description="Minutes added to or removed from the duration when reporting",
    )
    billed_contract_id: strawberry.ID | None = strawberry_django.field(
        description="The contract the client is billed for; null when it is the contract of the task",
    )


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

    @strawberry_django.field(description="Null for users who can't manage all time entries, also on their own entries")
    async def billing(self, root: TimeEntry, info: Info) -> TimeEntryBillingType | None:
        viewer = typing.cast("User", info.context.request.user)
        allowed = await info.context.dl.track.load_manages_time_entries.load(viewer)
        return typing.cast("TimeEntryBillingType", root) if allowed else None


# Change batch types are tagged NO_SCOPE: they are only reachable through the batch mutations (the write scope of
# each kind), `changeBatches` and `changeBatchItems` (change_audit:read), which carry the scopes.


@type_scope(ScopeTag.NO_SCOPE)
@strawberry.type
class ChangeBatchErrorType:
    index: int | None = strawberry.field(description="Position of the item in the batch. Empty for batch errors.")
    field: str
    messages: list[str]


@type_scope(ScopeTag.NO_SCOPE)
@strawberry.type
class ChangeBatchCreatedTargetType:
    client_id: str
    id: strawberry.ID


BATCH_VALUES_DESCRIPTION = "Tokens without context:read don't get the context keys of projects and contracts."


def readable_values(item, values: dict | None, info: Info) -> typing.Any:
    """
    The stored values without the context keys that the request's token can't read
    """
    context_keys = get_handler(item.kind).context_keys
    if not values or not context_keys or has_token_scope(info, ApiTokenScope.CONTEXT_READ):
        return values
    return {key: value for key, value in values.items() if key not in context_keys}


@type_scope(ScopeTag.NO_SCOPE)
@strawberry_django.type(ChangeBatchItem)
class ChangeBatchItemType:
    id: strawberry.ID
    batch_id: strawberry.ID
    index: int
    target_id: strawberry.ID | None = strawberry_django.field(
        description="Id of the changed record. Empty for a create until the batch is applied.",
    )
    user_id: strawberry.ID | None = strawberry_django.field(description="Owner of the time entry. Empty for other kinds.")

    @strawberry_django.field(only=["kind", "before"], description=BATCH_VALUES_DESCRIPTION)
    def before(self, info: Info) -> GenericScalar | None:  # type: ignore[reportInvalidTypeForm]
        return readable_values(self, self.before, info)

    @strawberry_django.field(only=["kind", "after"], description=BATCH_VALUES_DESCRIPTION)
    def after(self, info: Info) -> GenericScalar | None:  # type: ignore[reportInvalidTypeForm]
        return readable_values(self, self.after, info)

    restores_item_id: strawberry.ID | None = strawberry_django.field(
        description="For a restore item: the delete item whose record it re-creates.",
    )
    caused_by_item_id: strawberry.ID | None = strawberry_django.field(
        description=(
            "For a follow-on item: the item of the batch whose change causes this one, e.g. the contract item that"
            " moves the deadline with its contract."
        ),
    )

    kind = enum_field(ChangeBatchItem.kind)
    action = enum_field(ChangeBatchItem.action)
    action_display = enum_display_field(ChangeBatchItem.action)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(ChangeBatchItem, queryset)

    @strawberry_django.field(
        description="For a delete item: the restore item, of an applied batch, that re-created the record.",
    )
    async def restored_by_item_id(self, root: ChangeBatchItem, info: Info) -> strawberry.ID | None:
        if root.action != ChangeBatchItem.Action.DELETE:
            return None
        item_id = await info.context.dl.track.load_restored_by_item_id.load(root.pk)
        return None if item_id is None else strawberry.ID(str(item_id))

    @strawberry_django.field(description="Owner of the time entry. Empty for other kinds.")
    async def user(self, root: ChangeBatchItem, info: Info) -> UserType | None:
        if root.user_id is None:
            return None
        return await info.context.dl.user.load_user.load(root.user_id)


@type_scope(ScopeTag.NO_SCOPE)
@strawberry_django.type(ChangeBatch)
class ChangeBatchType:
    id: strawberry.ID
    actor_id: strawberry.ID
    api_token_id: strawberry.ID | None
    ip_address: str | None
    applied_api_token_id: strawberry.ID | None
    applied_ip: str | None
    created_at: strawberry.auto
    applied_at: strawberry.auto

    kind = enum_field(ChangeBatch.kind)
    kind_display = enum_display_field(ChangeBatch.kind)
    auth_method = enum_field(ChangeBatch.auth_method)
    auth_method_display = enum_display_field(ChangeBatch.auth_method)
    applied_auth_method = enum_field(ChangeBatch.applied_auth_method)
    applied_auth_method_display = enum_display_field(ChangeBatch.applied_auth_method)
    api_token_name = string_field(ChangeBatch.api_token_name)
    applied_api_token_name = string_field(ChangeBatch.applied_api_token_name)
    reason = string_field(ChangeBatch.reason)
    client_label = string_field(ChangeBatch.client_label)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(ChangeBatch, queryset)

    @strawberry_django.field(description="A planned batch past its expiry is shown as EXPIRED")
    def state(self, root: ChangeBatch) -> ChangeBatchStateEnum:  # type: ignore[reportInvalidTypeForm]
        return root.get_state()

    @strawberry_django.field
    def expires_at(self, root: ChangeBatch) -> datetime.datetime:
        return root.expires_at

    @strawberry_django.field(description="Errors that failed the apply")
    def failure(self, root: ChangeBatch) -> list[ChangeBatchErrorType] | None:
        if root.failure is None:
            return None
        return [ChangeBatchErrorType(**error) for error in root.failure]

    @strawberry_django.field(description="User who planned the batch")
    async def actor(self, root: ChangeBatch, info: Info) -> UserType:
        return await info.context.dl.user.load_user.load(root.actor_id)

    @strawberry_django.field(description="Number of items in the batch, follow-on items included")
    async def item_count(self, root: ChangeBatch, info: Info) -> int:
        return await info.context.dl.track.load_change_batch_item_count.load(root.pk)


@type_scope(ScopeTag.NO_SCOPE)
@strawberry_django.type(ChangeBatch, description="A batch with all its items, returned by the batch mutations")
class ChangeBatchWithItemsType(ChangeBatchType):
    @strawberry_django.field(
        description=(
            f"All items of the batch: at most {ChangeBatch.MAX_ITEMS} items of the batch's kind, then at most"
            f" {ChangeBatch.MAX_FOLLOW_ON_ITEMS} follow-on items"
        ),
    )
    async def items(self, root: ChangeBatch, info: Info) -> list[ChangeBatchItemType]:
        return await info.context.dl.track.load_change_batch_items.load(root.pk)

    @strawberry_django.field(description="Ids of the records created by an applied batch, by client id")
    async def created_targets(self, root: ChangeBatch, info: Info) -> list[ChangeBatchCreatedTargetType]:
        items = typing.cast(
            "list[ChangeBatchItem]",
            await info.context.dl.track.load_change_batch_items.load(root.pk),
        )
        return [
            ChangeBatchCreatedTargetType(client_id=item.after["clientId"], id=strawberry.ID(str(item.target_id)))
            for item in items
            if item.action == ChangeBatchItem.Action.CREATE and item.target_id is not None and item.after
        ]


@type_scope(ScopeTag.NO_SCOPE)
@strawberry.type
class ChangeBatchMutationResponseType:
    ok: bool = True
    errors: list[ChangeBatchErrorType] = strawberry.field(default_factory=list)
    result: ChangeBatchWithItemsType | None = None


def _id(value: int | None) -> strawberry.ID | None:
    return None if value is None else strawberry.ID(str(value))


@type_scope(ApiTokenScope.MY_TIME_ENTRY_READ)
@strawberry.type(
    description="Sums of a group of time entries. Group keys are empty when their dimension is not in groupBy.",
)
class TimeEntryAggregateRowType:
    # Group keys
    user_id: strawberry.ID | None = None
    department: UserDepartmentTypeEnum | None = strawberry.field(  # type: ignore[reportInvalidTypeForm]
        default=None,
        metadata=field_scope(ApiTokenScope.USER_READ),
    )
    project_id: strawberry.ID | None = strawberry.field(default=None, metadata=field_scope(ApiTokenScope.PROJECT_READ))
    contract_id: strawberry.ID | None = strawberry.field(default=None, metadata=field_scope(ApiTokenScope.PROJECT_READ))
    task_id: strawberry.ID | None = None
    client_id: strawberry.ID | None = strawberry.field(default=None, metadata=field_scope(ApiTokenScope.PROJECT_READ))
    date: datetime.date | None = None
    week: datetime.date | None = strawberry.field(default=None, description="Monday of the ISO week")
    month: datetime.date | None = strawberry.field(default=None, description="First day of the month")
    year: int | None = None
    weekday: int | None = strawberry.field(default=None, description="ISO weekday: 1 (Monday) to 7 (Sunday)")
    type: TimeEntryTypeEnum | None = None  # type: ignore[reportInvalidTypeForm]
    status: TimeEntryStatusEnum | None = None  # type: ignore[reportInvalidTypeForm]
    is_billable: bool | None = None

    # Metrics
    entry_count: int = 0
    total_minutes: int = strawberry.field(default=0, description="Sum of duration. Empty durations count as 0.")
    adjusted_minutes: int = strawberry.field(default=0, description="Sum of duration + duration adjustment")
    billable_minutes: int = strawberry.field(
        default=0,
        description="Sum of duration + duration adjustment of billable entries",
    )
    empty_duration_count: int = strawberry.field(default=0, description="Entries with an empty or zero duration")
    user_count: int = strawberry.field(default=0, description="Distinct users")
    project_count: int = strawberry.field(default=0, description="Distinct projects")
    day_count: int = strawberry.field(default=0, description="Distinct dates")
    first_date: datetime.date | None = None
    last_date: datetime.date | None = None

    @classmethod
    def from_row(cls, row: dict) -> "TimeEntryAggregateRowType":
        department = row.get("key_department")
        type_ = row.get("key_type")
        status = row.get("key_status")
        return cls(
            user_id=_id(row.get("key_user")),
            department=None if department is None else User.Department(department),
            project_id=_id(row.get("key_project")),
            contract_id=_id(row.get("key_contract")),
            task_id=_id(row.get("key_task")),
            client_id=_id(row.get("key_client")),
            date=row.get("key_date"),
            week=row.get("key_week"),
            month=row.get("key_month"),
            year=row.get("key_year"),
            weekday=row.get("key_weekday"),
            type=None if type_ is None else TimeEntry.Type(type_),
            status=None if status is None else TimeEntry.Status(status),
            is_billable=row.get("key_is_billable"),
            entry_count=row["entry_count"],
            total_minutes=row["total_minutes"],
            adjusted_minutes=row["adjusted_minutes"],
            billable_minutes=row["billable_minutes"],
            empty_duration_count=row["empty_duration_count"],
            user_count=row["user_count"],
            project_count=row["project_count"],
            day_count=row["day_count"],
            first_date=row["first_date"],
            last_date=row["last_date"],
        )

    @strawberry.field
    async def user(self, info: Info) -> UserType | None:
        if self.user_id is None:
            return None
        return await info.context.dl.user.load_user.load(int(self.user_id))

    @strawberry.field
    async def project(self, info: Info) -> ProjectType | None:
        if self.project_id is None:
            return None
        return await info.context.dl.project.load_project.load(int(self.project_id))

    @strawberry.field
    async def contract(self, info: Info) -> ContractType | None:
        if self.contract_id is None:
            return None
        return await info.context.dl.track.load_contract.load(int(self.contract_id))

    @strawberry.field
    async def task(self, info: Info) -> TaskType | None:
        if self.task_id is None:
            return None
        return await info.context.dl.track.load_task.load(int(self.task_id))

    @strawberry.field
    async def client(self, info: Info) -> ClientType | None:
        if self.client_id is None:
            return None
        return await info.context.dl.project.load_client.load(int(self.client_id))


@type_scope(ScopeTag.NO_SCOPE)
@strawberry.type
class TimeEntryAggregateListType:
    limit: int
    offset: int
    total_rows: int = strawberry.field(description="Number of groups, across all pages")
    rows: list[TimeEntryAggregateRowType]
    totals: TimeEntryAggregateRowType = strawberry.field(
        description="Sums of every entry that matches the date range and filters, before having. No group keys.",
    )
