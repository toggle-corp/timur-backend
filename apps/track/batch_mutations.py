import typing

import strawberry
from asgiref.sync import sync_to_async
from django.core.exceptions import PermissionDenied

from apps.api_token.scopes import ApiTokenScope, ScopeTag, check_token_any_scope, check_token_scopes, field_scope
from main.graphql.context import Info
from utils.strawberry.mutations import get_serializer_context, process_input_data
from utils.strawberry.transformers import convert_serializer_to_type

from .change_batches import HANDLERS, BatchError, ChangeHandler, apply_batch, discard_batch, get_handler, plan_batch
from .change_batches.contract import contract_handler
from .change_batches.deadline import deadline_handler
from .change_batches.event import event_handler
from .change_batches.project import project_handler
from .change_batches.quote import quote_handler
from .change_batches.task import task_handler
from .change_batches.time_entry import time_entry_handler
from .models import ChangeBatch, ChangeBatchItem
from .permissions import (
    change_batch_managers_only,
    contract_managers_only,
    deadline_managers_only,
    event_managers_only,
    project_managers_only,
    quote_managers_only,
    task_managers_only,
    time_entry_managers_only,
)
from .serializers import (
    ContractBatchCreateSerializer,
    ContractBatchUpdateSerializer,
    DeadlineBatchCreateSerializer,
    DeadlineBatchUpdateSerializer,
    EventBatchCreateSerializer,
    EventBatchUpdateSerializer,
    ProjectBatchUpdateSerializer,
    QuoteBatchCreateSerializer,
    QuoteBatchUpdateSerializer,
    TaskBatchCreateSerializer,
    TaskBatchUpdateSerializer,
    TimeEntryBatchCreateSerializer,
    TimeEntryBatchUpdateSerializer,
    parse_id,
)
from .types import ChangeBatchErrorType, ChangeBatchMutationResponseType

if typing.TYPE_CHECKING:
    from apps.user.models import User


TimeEntryBatchCreateInput = convert_serializer_to_type(TimeEntryBatchCreateSerializer, name="TimeEntryBatchCreateInput")
TimeEntryBatchUpdateInput = convert_serializer_to_type(TimeEntryBatchUpdateSerializer, name="TimeEntryBatchUpdateInput")
TaskBatchCreateInput = convert_serializer_to_type(TaskBatchCreateSerializer, name="TaskBatchCreateInput")
TaskBatchUpdateInput = convert_serializer_to_type(TaskBatchUpdateSerializer, name="TaskBatchUpdateInput")
ContractBatchCreateInput = convert_serializer_to_type(ContractBatchCreateSerializer, name="ContractBatchCreateInput")
ContractBatchUpdateInput = convert_serializer_to_type(ContractBatchUpdateSerializer, name="ContractBatchUpdateInput")
ProjectBatchUpdateInput = convert_serializer_to_type(ProjectBatchUpdateSerializer, name="ProjectBatchUpdateInput")
DeadlineBatchCreateInput = convert_serializer_to_type(DeadlineBatchCreateSerializer, name="DeadlineBatchCreateInput")
DeadlineBatchUpdateInput = convert_serializer_to_type(DeadlineBatchUpdateSerializer, name="DeadlineBatchUpdateInput")
EventBatchCreateInput = convert_serializer_to_type(EventBatchCreateSerializer, name="EventBatchCreateInput")
EventBatchUpdateInput = convert_serializer_to_type(EventBatchUpdateSerializer, name="EventBatchUpdateInput")
QuoteBatchCreateInput = convert_serializer_to_type(QuoteBatchCreateSerializer, name="QuoteBatchCreateInput")
QuoteBatchUpdateInput = convert_serializer_to_type(QuoteBatchUpdateSerializer, name="QuoteBatchUpdateInput")

ITEMS_DESCRIPTION = f"At most {ChangeBatch.MAX_ITEMS} items"
CLIENT_LABEL_DESCRIPTION = "Free text to identify the script or tool that planned the batch"


@strawberry.input(description="The record that a delete, archive or unarchive item changes")
class ChangeBatchTargetInput:
    id: strawberry.ID


@strawberry.input(
    description=(
        "The delete item, of an applied batch of the same kind, whose record a restore item re-creates with its original id"
    ),
)
class ChangeBatchRestoreInput:
    item_id: strawberry.ID


@strawberry.input
class TimeEntryBatchDeleteInput:
    id: strawberry.ID


@strawberry.input(one_of=True, description="One change. Set exactly one of create, update, delete or restore.")
class TimeEntryBatchItemInput:
    create: TimeEntryBatchCreateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    update: TimeEntryBatchUpdateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    delete: TimeEntryBatchDeleteInput | None = strawberry.UNSET
    restore: ChangeBatchRestoreInput | None = strawberry.UNSET


@strawberry.input
class TimeEntryBatchPlanInput:
    reason: str
    items: list[TimeEntryBatchItemInput] = strawberry.field(description=ITEMS_DESCRIPTION)
    client_label: str | None = strawberry.field(default=strawberry.UNSET, description=CLIENT_LABEL_DESCRIPTION)


ARCHIVABLE_ITEM_DESCRIPTION = "One change. Set exactly one of create, update, delete, restore, archive or unarchive."


@strawberry.input(one_of=True, description=ARCHIVABLE_ITEM_DESCRIPTION)
class TaskBatchItemInput:
    create: TaskBatchCreateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    update: TaskBatchUpdateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    delete: ChangeBatchTargetInput | None = strawberry.UNSET
    restore: ChangeBatchRestoreInput | None = strawberry.UNSET
    archive: ChangeBatchTargetInput | None = strawberry.UNSET
    unarchive: ChangeBatchTargetInput | None = strawberry.UNSET


@strawberry.input
class TaskBatchPlanInput:
    reason: str
    items: list[TaskBatchItemInput] = strawberry.field(description=ITEMS_DESCRIPTION)
    client_label: str | None = strawberry.field(default=strawberry.UNSET, description=CLIENT_LABEL_DESCRIPTION)


@strawberry.input(one_of=True, description=ARCHIVABLE_ITEM_DESCRIPTION)
class ContractBatchItemInput:
    create: ContractBatchCreateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    update: ContractBatchUpdateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    delete: ChangeBatchTargetInput | None = strawberry.UNSET
    restore: ChangeBatchRestoreInput | None = strawberry.UNSET
    archive: ChangeBatchTargetInput | None = strawberry.UNSET
    unarchive: ChangeBatchTargetInput | None = strawberry.UNSET


@strawberry.input
class ContractBatchPlanInput:
    reason: str
    items: list[ContractBatchItemInput] = strawberry.field(description=ITEMS_DESCRIPTION)
    client_label: str | None = strawberry.field(default=strawberry.UNSET, description=CLIENT_LABEL_DESCRIPTION)


@strawberry.input
class ProjectBatchItemInput:
    update: ProjectBatchUpdateInput  # type: ignore[reportInvalidTypeForm]


@strawberry.input
class ProjectBatchPlanInput:
    reason: str
    items: list[ProjectBatchItemInput] = strawberry.field(description=ITEMS_DESCRIPTION)
    client_label: str | None = strawberry.field(default=strawberry.UNSET, description=CLIENT_LABEL_DESCRIPTION)


@strawberry.input(one_of=True, description=ARCHIVABLE_ITEM_DESCRIPTION)
class DeadlineBatchItemInput:
    create: DeadlineBatchCreateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    update: DeadlineBatchUpdateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    delete: ChangeBatchTargetInput | None = strawberry.UNSET
    restore: ChangeBatchRestoreInput | None = strawberry.UNSET
    archive: ChangeBatchTargetInput | None = strawberry.UNSET
    unarchive: ChangeBatchTargetInput | None = strawberry.UNSET


@strawberry.input
class DeadlineBatchPlanInput:
    reason: str
    items: list[DeadlineBatchItemInput] = strawberry.field(description=ITEMS_DESCRIPTION)
    client_label: str | None = strawberry.field(default=strawberry.UNSET, description=CLIENT_LABEL_DESCRIPTION)


ITEM_DESCRIPTION = "One change. Set exactly one of create, update, delete or restore."


@strawberry.input(one_of=True, description=ITEM_DESCRIPTION)
class EventBatchItemInput:
    create: EventBatchCreateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    update: EventBatchUpdateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    delete: ChangeBatchTargetInput | None = strawberry.UNSET
    restore: ChangeBatchRestoreInput | None = strawberry.UNSET


@strawberry.input
class EventBatchPlanInput:
    reason: str
    items: list[EventBatchItemInput] = strawberry.field(description=ITEMS_DESCRIPTION)
    client_label: str | None = strawberry.field(default=strawberry.UNSET, description=CLIENT_LABEL_DESCRIPTION)


@strawberry.input(one_of=True, description=ITEM_DESCRIPTION)
class QuoteBatchItemInput:
    create: QuoteBatchCreateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    update: QuoteBatchUpdateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    delete: ChangeBatchTargetInput | None = strawberry.UNSET
    restore: ChangeBatchRestoreInput | None = strawberry.UNSET


@strawberry.input
class QuoteBatchPlanInput:
    reason: str
    items: list[QuoteBatchItemInput] = strawberry.field(description=ITEMS_DESCRIPTION)
    client_label: str | None = strawberry.field(default=strawberry.UNSET, description=CLIENT_LABEL_DESCRIPTION)


def _response(batch: ChangeBatch | None, errors: list[BatchError]) -> ChangeBatchMutationResponseType:
    return ChangeBatchMutationResponseType(
        ok=not errors,
        errors=[ChangeBatchErrorType(**error.as_dict()) for error in errors],
        result=batch,  # type: ignore[reportArgumentType]
    )


BATCH_NOT_FOUND = [BatchError(None, "nonFieldErrors", ["Batch not found."])]


async def _plan(handler: ChangeHandler, data, info: Info) -> ChangeBatchMutationResponseType:
    input_data = process_input_data(data)
    assert isinstance(input_data, dict)
    batch, errors = await sync_to_async(plan_batch)(
        handler,
        info.context.request,
        get_serializer_context(info, None),
        reason=input_data["reason"],
        client_label=input_data.get("client_label"),
        items=input_data["items"],
    )
    return _response(batch, errors)


def _get_own_batch_kind(batch_id: int, user: "User") -> int | None:
    return ChangeBatch.objects.filter(pk=batch_id, actor_id=user.pk).values_list("kind", flat=True).first()


async def _get_batch_handler(id: strawberry.ID, info: Info) -> tuple[int | None, ChangeHandler | None]:  # noqa: A002
    """
    The batch id and the handler of its kind, after checking the user's permission and the token's scope for the
    kind. None for an unknown batch and for a batch planned by another user, so the checks of the kind don't reveal
    other users' batches
    """
    check_token_any_scope(info, *(handler.write_scope for handler in HANDLERS.values()))
    batch_id = parse_id(id)
    if batch_id is None:
        return None, None
    user = typing.cast("User", info.context.request.user)
    kind = await sync_to_async(_get_own_batch_kind)(batch_id, user)
    if kind is None:
        return None, None
    handler = get_handler(kind)
    if not await sync_to_async(handler.has_permission)(user):
        raise PermissionDenied(handler.permission_message)
    check_token_scopes(info, handler.write_scope)
    return batch_id, handler


def _get_follow_on_kinds(batch_id: int, kind: int) -> list[int]:
    return list(
        ChangeBatchItem.objects.filter(batch=batch_id)
        .exclude(kind=kind)
        .values_list("kind", flat=True)
        .distinct()
        .order_by("kind"),
    )


async def _check_follow_on_kinds(batch_id: int, handler: ChangeHandler, info: Info):
    """
    The user's permission and the token's scope for the kinds of the batch's follow-on items, as for the batch's kind
    """
    user = typing.cast("User", info.context.request.user)
    for kind in await sync_to_async(_get_follow_on_kinds)(batch_id, handler.kind):
        follow_on_handler = get_handler(kind)
        if not await sync_to_async(follow_on_handler.has_permission)(user):
            raise PermissionDenied(follow_on_handler.permission_message)
        check_token_scopes(info, follow_on_handler.write_scope)


@strawberry.type
class PrivateMutation:
    @strawberry.mutation(
        description="Validate changes to the time entries of any user and store them as a planned batch",
        extensions=[time_entry_managers_only()],
        metadata=field_scope(ApiTokenScope.TIME_ENTRY_WRITE),
    )
    async def plan_time_entry_batch(self, data: TimeEntryBatchPlanInput, info: Info) -> ChangeBatchMutationResponseType:
        return await _plan(time_entry_handler, data, info)

    @strawberry.mutation(
        description="Validate changes to tasks and store them as a planned batch",
        extensions=[task_managers_only()],
        metadata=field_scope(ApiTokenScope.TASK_WRITE),
    )
    async def plan_task_batch(self, data: TaskBatchPlanInput, info: Info) -> ChangeBatchMutationResponseType:
        return await _plan(task_handler, data, info)

    @strawberry.mutation(
        description="Validate changes to contracts and store them as a planned batch",
        extensions=[contract_managers_only()],
        metadata=field_scope(ApiTokenScope.CONTRACT_WRITE),
    )
    async def plan_contract_batch(self, data: ContractBatchPlanInput, info: Info) -> ChangeBatchMutationResponseType:
        return await _plan(contract_handler, data, info)

    @strawberry.mutation(
        description="Validate changes to projects and store them as a planned batch",
        extensions=[project_managers_only()],
        metadata=field_scope(ApiTokenScope.PROJECT_WRITE),
    )
    async def plan_project_batch(self, data: ProjectBatchPlanInput, info: Info) -> ChangeBatchMutationResponseType:
        return await _plan(project_handler, data, info)

    @strawberry.mutation(
        description="Validate changes to deadlines and store them as a planned batch",
        extensions=[deadline_managers_only()],
        metadata=field_scope(ApiTokenScope.DEADLINE_WRITE),
    )
    async def plan_deadline_batch(self, data: DeadlineBatchPlanInput, info: Info) -> ChangeBatchMutationResponseType:
        return await _plan(deadline_handler, data, info)

    @strawberry.mutation(
        description="Validate changes to events and holidays and store them as a planned batch",
        extensions=[event_managers_only()],
        metadata=field_scope(ApiTokenScope.EVENT_WRITE),
    )
    async def plan_event_batch(self, data: EventBatchPlanInput, info: Info) -> ChangeBatchMutationResponseType:
        return await _plan(event_handler, data, info)

    @strawberry.mutation(
        description="Validate changes to stand-up quotes and store them as a planned batch",
        extensions=[quote_managers_only()],
        metadata=field_scope(ApiTokenScope.QUOTE_WRITE),
    )
    async def plan_quote_batch(self, data: QuoteBatchPlanInput, info: Info) -> ChangeBatchMutationResponseType:
        return await _plan(quote_handler, data, info)

    @strawberry.mutation(
        description=(
            "Write the changes of a planned batch, in one transaction. Only the user who planned it can apply it."
            " Needs the permission and, for tokens, the write scope of the batch's kind, and of the kinds of its"
            " follow-on items."
        ),
        extensions=[change_batch_managers_only()],
        metadata=field_scope(ScopeTag.NO_SCOPE),
    )
    async def apply_change_batch(
        self,
        id: strawberry.ID,  # noqa: A002
        info: Info,
    ) -> ChangeBatchMutationResponseType:
        batch_id, handler = await _get_batch_handler(id, info)
        if batch_id is None or handler is None:
            return _response(None, BATCH_NOT_FOUND)
        await _check_follow_on_kinds(batch_id, handler, info)
        batch, errors = await sync_to_async(apply_batch)(
            info.context.request,
            batch_id,
            get_serializer_context(info, None),
        )
        return _response(batch, errors)

    @strawberry.mutation(
        description=(
            "Discard a planned batch. Only the user who planned it can discard it."
            " Needs the permission and, for tokens, the write scope of the batch's kind."
        ),
        extensions=[change_batch_managers_only()],
        metadata=field_scope(ScopeTag.NO_SCOPE),
    )
    async def discard_change_batch(
        self,
        id: strawberry.ID,  # noqa: A002
        info: Info,
    ) -> ChangeBatchMutationResponseType:
        batch_id, _handler = await _get_batch_handler(id, info)
        if batch_id is None:
            return _response(None, BATCH_NOT_FOUND)
        batch, errors = await sync_to_async(discard_batch)(batch_id, info.context.request.user)  # type: ignore[reportArgumentType]
        return _response(batch, errors)
