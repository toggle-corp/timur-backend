import re

import strawberry
from asgiref.sync import sync_to_async

from apps.api_token.scopes import ApiTokenScope, field_scope
from main.graphql.context import Info
from utils.strawberry.mutations import get_serializer_context, process_input_data
from utils.strawberry.transformers import convert_serializer_to_type

from .batches import BatchError, apply_batch, discard_batch, plan_batch
from .models import TimeEntryBatch
from .permissions import time_entry_managers_only
from .serializers import TimeEntryBatchCreateSerializer, TimeEntryBatchUpdateSerializer
from .types import TimeEntryBatchErrorType, TimeEntryBatchMutationResponseType

TimeEntryBatchCreateInput = convert_serializer_to_type(TimeEntryBatchCreateSerializer, name="TimeEntryBatchCreateInput")
TimeEntryBatchUpdateInput = convert_serializer_to_type(TimeEntryBatchUpdateSerializer, name="TimeEntryBatchUpdateInput")


@strawberry.input
class TimeEntryBatchDeleteInput:
    id: strawberry.ID


@strawberry.input(one_of=True, description="One change. Set exactly one of create, update or delete.")
class TimeEntryBatchItemInput:
    create: TimeEntryBatchCreateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    update: TimeEntryBatchUpdateInput | None = strawberry.UNSET  # type: ignore[reportInvalidTypeForm]
    delete: TimeEntryBatchDeleteInput | None = strawberry.UNSET


@strawberry.input
class TimeEntryBatchPlanInput:
    reason: str
    items: list[TimeEntryBatchItemInput] = strawberry.field(
        description=f"At most {TimeEntryBatch.MAX_ITEMS} items",
    )
    client_label: str | None = strawberry.field(
        default=strawberry.UNSET,
        description="Free text to identify the script or tool that planned the batch",
    )


def _response(batch: TimeEntryBatch | None, errors: list[BatchError]) -> TimeEntryBatchMutationResponseType:
    return TimeEntryBatchMutationResponseType(
        ok=not errors,
        errors=[TimeEntryBatchErrorType(**error.as_dict()) for error in errors],
        result=batch,  # type: ignore[reportArgumentType]
    )


BATCH_ID_RE = re.compile(r"[0-9]{1,18}")


def _parse_batch_id(value: strawberry.ID) -> int | None:
    return int(value) if BATCH_ID_RE.fullmatch(value) else None


BATCH_NOT_FOUND = [BatchError(None, "nonFieldErrors", ["Batch not found."])]


@strawberry.type
class PrivateMutation:
    @strawberry.mutation(
        description="Validate changes to the time entries of any user and store them as a planned batch",
        extensions=[time_entry_managers_only()],
        metadata=field_scope(ApiTokenScope.ALL_TIME_ENTRY_WRITE),
    )
    async def plan_time_entry_batch(self, data: TimeEntryBatchPlanInput, info: Info) -> TimeEntryBatchMutationResponseType:
        input_data = process_input_data(data)
        assert isinstance(input_data, dict)
        batch, errors = await sync_to_async(plan_batch)(
            info.context.request,
            get_serializer_context(info, None),
            reason=input_data["reason"],
            client_label=input_data.get("client_label"),
            items=input_data["items"],
        )
        return _response(batch, errors)

    @strawberry.mutation(
        description="Write the changes of a planned batch, in one transaction. Only the user who planned it can apply it",
        extensions=[time_entry_managers_only()],
        metadata=field_scope(ApiTokenScope.ALL_TIME_ENTRY_WRITE),
    )
    async def apply_time_entry_batch(
        self,
        id: strawberry.ID,  # noqa: A002
        info: Info,
    ) -> TimeEntryBatchMutationResponseType:
        batch_id = _parse_batch_id(id)
        if batch_id is None:
            return _response(None, BATCH_NOT_FOUND)
        batch, errors = await sync_to_async(apply_batch)(
            info.context.request,
            batch_id,
            get_serializer_context(info, None),
        )
        return _response(batch, errors)

    @strawberry.mutation(
        description="Discard a planned batch. Only the user who planned it can discard it",
        extensions=[time_entry_managers_only()],
        metadata=field_scope(ApiTokenScope.ALL_TIME_ENTRY_WRITE),
    )
    async def discard_time_entry_batch(
        self,
        id: strawberry.ID,  # noqa: A002
        info: Info,
    ) -> TimeEntryBatchMutationResponseType:
        batch_id = _parse_batch_id(id)
        if batch_id is None:
            return _response(None, BATCH_NOT_FOUND)
        batch, errors = await sync_to_async(discard_batch)(batch_id, info.context.request.user)  # type: ignore[reportArgumentType]
        return _response(batch, errors)
