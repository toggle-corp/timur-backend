import datetime
import typing

import strawberry
import strawberry_django
from asgiref.sync import sync_to_async
from django.db import models
from django.utils import timezone

from main.graphql.context import Info

from .enums import ApiTokenScopeEnum
from .scopes import ApiTokenScope, ScopeTag, field_scope, get_usable_scopes
from .types import ApiTokenType

if typing.TYPE_CHECKING:
    from apps.user.models import User

HIDE_AFTER_DAYS = 30


@strawberry.type
class PrivateQuery:
    @strawberry_django.field(
        description="Your tokens: active, and expired or revoked within the last 30 days.",
        metadata=field_scope(ScopeTag.SESSION_ONLY),
    )
    async def my_api_tokens(self, info: Info) -> list[ApiTokenType]:
        hide_before = timezone.now() - datetime.timedelta(days=HIDE_AFTER_DAYS)
        qs = (
            ApiTokenType.get_queryset(None, None, info)
            .filter(user=info.context.request.user)
            .filter(
                # Revoked: visible for 30 days after revoked_at, whatever the expiry
                models.Q(revoked_at__gte=hide_before)
                # Not revoked: active, or expired within the last 30 days
                | models.Q(revoked_at__isnull=True, expires_at__gte=hide_before),
            )
            .order_by("-created_at", "-id")
        )
        return [token async for token in qs]

    @strawberry_django.field(
        description="Scopes that work for you. The others need a permission you don't have (see requiredPermission).",
        metadata=field_scope(ScopeTag.SESSION_ONLY),
    )
    async def my_usable_api_token_scopes(self, info: Info) -> list[ApiTokenScopeEnum]:  # type: ignore[reportInvalidTypeForm]
        user = typing.cast("User", info.context.request.user)
        scopes: list[ApiTokenScope] = await sync_to_async(get_usable_scopes)(user)
        return scopes  # type: ignore[reportReturnType]
