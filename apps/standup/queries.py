import datetime
import typing

import strawberry
import strawberry_django

from apps.api_token.scopes import ApiTokenScope, ScopeTag, field_scope
from apps.standup.models import DailyUserStandup
from utils.strawberry.paginations import CountList, pagination_field

from .filters import QuoteFilter
from .orders import QuoteOrder
from .types import DailyStandUpType, QuoteType


@strawberry.type
class PrivateQuery:
    # Paginated ----------------------------
    quotes: CountList[QuoteType] = pagination_field(
        pagination=True,
        filters=QuoteFilter,
        order=QuoteOrder,
        metadata=field_scope(ApiTokenScope.QUOTE_READ),
    )

    # Single ----------------------------
    @strawberry_django.field(metadata=field_scope(ScopeTag.SESSION_ONLY))
    async def daily_standup(self, date: datetime.date) -> DailyStandUpType:
        standup, _ = await DailyUserStandup.objects.aget_or_create(date=date)
        return typing.cast("DailyStandUpType", standup)
