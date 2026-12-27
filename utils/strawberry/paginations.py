from __future__ import annotations

import typing
from collections.abc import Callable  # noqa: TC003
from functools import cached_property
from typing import Any, Generic, TypeVar

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import models  # noqa: TC002
from django.db.models import F, OrderBy
from strawberry_django.fields.field import StrawberryDjangoField
from strawberry_django.filters import apply as apply_filters
from strawberry_django.ordering import apply as apply_orders
from strawberry_django.pagination import (
    OffsetPaginationInput,
    StrawberryDjangoPagination,
)
from strawberry_django.resolvers import django_resolver
from strawberry_django.utils.typing import unwrap_type

import strawberry
from apps.api_token.scopes import ScopeTag, type_scope
from main.graphql.limits import invalid_argument_error

if typing.TYPE_CHECKING:
    from strawberry.types import Info


def process_pagination(pagination: OffsetPaginationInput | None, max_limit: int | None = None) -> OffsetPaginationInput:
    """
    Mutate pagination object to make sure limit is at most `max_limit` (default: STRAWBERRY_MAX_PAGINATION_LIMIT).
    A limit of -1 (the input's default) gives the default page size, and 0 an empty page. A negative offset or a limit
    below -1 raises a GraphQL error
    """
    if pagination is strawberry.UNSET or pagination is None:
        pagination = OffsetPaginationInput(
            offset=0,
            limit=settings.STRAWBERRY_DEFAULT_PAGINATION_LIMIT,
        )
    if pagination.offset < 0:
        raise invalid_argument_error("Pagination offset can't be negative.", "pagination.offset")
    if pagination.limit < -1:
        raise invalid_argument_error("Pagination limit can't be negative.", "pagination.limit")
    if pagination.limit == -1:
        pagination.limit = settings.STRAWBERRY_DEFAULT_PAGINATION_LIMIT
    if max_limit is None:
        max_limit = typing.cast("int", settings.STRAWBERRY_MAX_PAGINATION_LIMIT)
    pagination.limit = min(pagination.limit, max_limit)
    return pagination


def apply_pagination(pagination, queryset):
    pagination = process_pagination(pagination)
    start = pagination.offset
    stop = start + pagination.limit
    return queryset[start:stop]


def _orders_by_pk(model: type[models.Model], order_field: Any) -> bool:
    if isinstance(order_field, OrderBy):
        order_field = order_field.expression
    if isinstance(order_field, F):
        order_field = order_field.name
    if not isinstance(order_field, str):
        return False
    pk = model._meta.pk
    return order_field.removeprefix("-") in {"pk", pk.name, pk.attname} if pk else False


def order_by_pk_last(queryset: models.QuerySet) -> models.QuerySet:
    """
    `queryset` in its order with the primary key as the last tiebreaker, so offset pages neither skip nor repeat rows.
    Newest first (`-pk`) when no order is given
    """
    order_by = queryset.query.order_by
    if not order_by:
        return queryset.order_by("-pk")
    if any(_orders_by_pk(queryset.model, order_field) for order_field in order_by):
        return queryset
    return queryset.order_by(*order_by, "pk")


class CountBeforePaginationMonkeyPatch(StrawberryDjangoPagination):
    @typing.override
    def get_queryset(
        self,
        queryset: models.QuerySet[Any],
        info,
        pagination=strawberry.UNSET,
        **kwargs,
    ) -> models.QuerySet:
        queryset = apply_pagination(pagination, queryset)
        return super(StrawberryDjangoPagination, self).get_queryset(
            queryset,
            info,
            **kwargs,
        )


StrawberryDjangoPagination.get_queryset = (  # type: ignore[reportGeneralTypeIssues]
    CountBeforePaginationMonkeyPatch.get_queryset
)
OffsetPaginationInput.limit = 1  # TODO: This is not working

DjangoModelTypeVar = TypeVar("DjangoModelTypeVar")


@type_scope(ScopeTag.NO_SCOPE)
@strawberry.type
class CountList(Generic[DjangoModelTypeVar]):
    limit: int
    offset: int
    queryset: strawberry.Private[
        models.QuerySet[DjangoModelTypeVar] | list[DjangoModelTypeVar]  # type: ignore[reportGeneralTypeIssues]
    ]
    get_count: strawberry.Private[Callable]

    @strawberry.field
    async def count(self) -> int:
        return await self.get_count()

    @strawberry.field
    async def items(self) -> list[DjangoModelTypeVar]:
        queryset = self.queryset
        if type(queryset) in [list, tuple]:
            return list(queryset)
        return [d async for d in queryset]  # type: ignore[reportGeneralTypeIssues]


class StrawberryDjangoCountList(StrawberryDjangoField):
    def __init__(self, *args, max_limit: int | None = None, **kwargs):
        self.max_limit = max_limit
        super().__init__(*args, **kwargs)

    @typing.override
    def __copy__(self) -> typing.Self:
        new_field = super().__copy__()
        new_field.max_limit = self.max_limit
        return new_field

    @cached_property
    def is_list(self) -> bool:
        return True

    @cached_property
    def django_model(self) -> type[models.Model] | None:
        super().django_model  # noqa: B018  # TODO: Remove this?
        # Hack to get the nested type of `CountList` to register
        # as the type of this field
        items_type = [
            f.type
            for f in self.type.__strawberry_definition__.fields  # type: ignore[reportGeneralTypeIssues]
            if f.name == "items"
        ]
        if len(items_type) > 0:
            type_ = unwrap_type(items_type[0])
            self._base_type = type_
            return type_.__strawberry_django_definition__.model  # type: ignore[reportGeneralTypeIssues]
        return None

    @typing.override
    def get_result(
        self,
        source: models.Model | None,
        info: Any,
        args: list[Any],
        kwargs: dict[str, Any],
    ):
        return self.resolver(source, info, args, kwargs)

    @typing.override
    def resolver(
        self,
        source: Any,
        info: Info | None,
        args: list[Any],
        kwargs: dict[str, Any],
    ) -> Any:
        pk: int = kwargs.get("pk", strawberry.UNSET)
        filters: type = kwargs.get("filters", strawberry.UNSET)
        order: type = kwargs.get("order", strawberry.UNSET)
        pagination: OffsetPaginationInput = kwargs.get("pagination", strawberry.UNSET)

        if self.django_model is None or self._base_type is None:
            # This needs to be fixed by developers
            raise Exception("django_model should be defined!!")

        queryset = self.django_model.objects.all()

        type_ = self._base_type
        type_ = unwrap_type(type_)
        get_queryset = getattr(type_, "get_queryset", None)
        if get_queryset:
            queryset = get_queryset(type_, queryset, info)

        queryset = apply_filters(filters, queryset, info, pk)

        queryset = order_by_pk_last(apply_orders(order, queryset, info=info))

        _current_queryset = queryset._chain()  # type: ignore[reportGeneralTypeIssues]

        @sync_to_async
        def get_count():
            return _current_queryset.values("pk").count()

        pagination = process_pagination(pagination, max_limit=self.max_limit)

        queryset = self.apply_pagination(queryset, pagination)
        return CountList[self._base_type](  # type: ignore[reportGeneralTypeIssues]
            get_count=get_count,
            queryset=queryset,
            limit=pagination.limit,
            offset=pagination.offset,
        )


def get_count_list(
    base_type: type,
    queryset: models.QuerySet,
    info: Info,
    *,
    filters=None,
    order=None,
    pagination: OffsetPaginationInput | None = None,
    max_limit: int | None = None,
) -> CountList:
    """
    A page of `queryset` with filters and order applied, as returned by `pagination_field`. For resolvers that
    build the queryset themselves
    """
    queryset = apply_filters(filters, queryset, info, None)
    queryset = order_by_pk_last(apply_orders(order, queryset, info=info))
    count_queryset = queryset._chain()  # type: ignore[reportGeneralTypeIssues]

    @sync_to_async
    def get_count():
        return count_queryset.values("pk").count()

    pagination = process_pagination(pagination, max_limit=max_limit)
    return CountList[
        base_type
    ](  # type: ignore[reportGeneralTypeIssues]
        get_count=get_count,
        queryset=queryset[pagination.offset : pagination.offset + pagination.limit],
        limit=pagination.limit,
        offset=pagination.offset,
    )


def pagination_field(
    resolver=None,
    *,
    name=None,
    field_name=None,
    filters=strawberry.UNSET,
    default=strawberry.UNSET,
    max_limit: int | None = None,
    **kwargs,
) -> Any:
    """
    `max_limit` caps the page size of this field, in place of STRAWBERRY_MAX_PAGINATION_LIMIT
    """
    field_ = StrawberryDjangoCountList(
        python_name=None,
        graphql_name=name,
        type_annotation=None,
        filters=filters,
        django_name=field_name,
        default=default,
        max_limit=max_limit,
        **kwargs,
    )
    if resolver:
        resolver = django_resolver(resolver)
        return field_(resolver)
    return field_
