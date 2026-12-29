import datetime
import typing

import strawberry
import strawberry_django
from django.db import models

from apps.api_token.scopes import ApiTokenScope, field_scope
from apps.track.permissions import time_entry_viewers_only
from main.graphql.context import Info
from main.graphql.limits import limit_error

from .models import Journal
from .types import JournalType, UserAvailabilityType

USER_AVAILABILITIES_MAX_DAYS = 366


@strawberry.type
class PrivateQuery:
    @strawberry_django.field(metadata=field_scope(ApiTokenScope.JOURNAL_READ))
    async def journal(
        self,
        info: Info,
        date: datetime.date,
    ) -> JournalType | None:
        return (
            await JournalType.get_queryset(None, None, info)
            .filter(
                user=info.context.request.user,
                date=date,
            )
            .afirst()
        )

    @strawberry_django.field(
        description=(
            "Leave and work-from-home days of all users, one item per user and day with leave or work from home,"
            " ordered by date and user. Superusers and users who can view or manage all time entries only."
            f" dateGte..dateLte covers at most {USER_AVAILABILITIES_MAX_DAYS} days."
        ),
        extensions=[time_entry_viewers_only()],
        metadata=field_scope(ApiTokenScope.LEAVE_READ),
    )
    async def user_availabilities(
        self,
        info: Info,
        date_gte: datetime.date,
        date_lte: datetime.date,
        users: list[strawberry.ID] | None = None,
        leave_only: typing.Annotated[
            bool,
            strawberry.argument(description="Only days with leave"),
        ] = False,
    ) -> list[UserAvailabilityType]:
        if (date_lte - date_gte).days + 1 > USER_AVAILABILITIES_MAX_DAYS:
            raise limit_error(f"Date range can be at most {USER_AVAILABILITIES_MAX_DAYS} days.", "date_range")
        qs = Journal.objects.filter(
            models.Q(leave_type__isnull=False) | models.Q(wfh_type__isnull=False),
            date__gte=date_gte,
            date__lte=date_lte,
        )
        if users is not None:
            qs = qs.filter(user__in=users)
        if leave_only:
            qs = qs.filter(leave_type__isnull=False)
        qs = qs.only("id", "user_id", "date", "leave_type", "wfh_type").order_by("date", "user_id")
        return [journal async for journal in qs]  # type: ignore[reportReturnType]
