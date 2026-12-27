import strawberry

from apps.api_token.scopes import ApiTokenScope, field_scope
from main.graphql.context import Info
from utils.common import get_object_or_404_async
from utils.strawberry.mutations import (
    BulkMutationResponseType,
    CudMutationResponseType,
    ModelMutation,
    MutationResponseType,
)

from .serializers import TimeEntryBulkSerializer, TimeEntrySerializer
from .types import TimeEntryType

TimeEntryMutation = ModelMutation("TimeEntry", TimeEntrySerializer)
# FIXME: remove this later
TimeEntryBulkMutation = ModelMutation("TimeEntryBulk", TimeEntryBulkSerializer)
TimeEntryCudMutation = ModelMutation("TimeEntryCud", TimeEntryBulkSerializer)


@strawberry.type
class PrivateMutation:
    @strawberry.mutation(metadata=field_scope(ApiTokenScope.MY_TIME_ENTRY_WRITE))
    async def create_time_entry(
        self,
        data: TimeEntryMutation.InputType,  # type: ignore[reportInvalidTypeForm]
        info: Info,
    ) -> MutationResponseType[TimeEntryType]:
        return await TimeEntryMutation.handle_create_mutation(data, info, None)

    @strawberry.mutation(metadata=field_scope(ApiTokenScope.MY_TIME_ENTRY_WRITE))
    async def update_time_entry(
        self,
        id: strawberry.ID,  # noqa: A002
        data: TimeEntryMutation.PartialInputType,  # type: ignore[reportInvalidTypeForm]
        info: Info,
    ) -> MutationResponseType[TimeEntryType]:
        queryset = TimeEntryType.get_queryset(None, None, info).filter(user=info.context.request.user)
        instance = await get_object_or_404_async(queryset, id=id)
        return await TimeEntryMutation.handle_update_mutation(data, info, None, queryset, instance.pk)

    # FIXME: remove this later
    @strawberry.mutation(metadata=field_scope(ApiTokenScope.MY_TIME_ENTRY_WRITE))
    async def bulk_time_entry(
        self,
        info: Info,
        items: list[TimeEntryBulkMutation.InputType] | None = [],  # type: ignore[reportInvalidTypeForm]
        delete_ids: list[strawberry.ID] | None = [],
    ) -> BulkMutationResponseType[TimeEntryType]:
        queryset = TimeEntryType.get_queryset(None, None, info).filter(user=info.context.request.user)

        return await TimeEntryBulkMutation.handle_bulk_mutation(
            queryset,
            items,
            delete_ids,
            info,
            None,
        )

    @strawberry.mutation(metadata=field_scope(ApiTokenScope.MY_TIME_ENTRY_WRITE))
    async def cud_time_entry(
        self,
        info: Info,
        create_items: list[TimeEntryBulkMutation.InputType] | None = [],  # type: ignore[reportInvalidTypeForm]
        update_items: list[TimeEntryBulkMutation.PartialInputType] | None = [],  # type: ignore[reportInvalidTypeForm]
        delete_ids: list[strawberry.ID] | None = [],
    ) -> CudMutationResponseType[TimeEntryType]:
        queryset = TimeEntryType.get_queryset(None, None, info).filter(user=info.context.request.user)

        return await TimeEntryCudMutation.handle_cud_mutation(
            queryset,
            create_items,
            update_items,
            delete_ids,
            info,
            None,
        )
