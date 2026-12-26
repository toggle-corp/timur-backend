import datetime

import strawberry
import strawberry_django
from asgiref.sync import sync_to_async
from django.utils import timezone

from apps.api_token.scopes import ApiTokenScope, ScopeTag, field_scope, type_scope
from apps.common.models import Event
from apps.common.views import get_login_expire
from apps.journal.enums import JournalLeaveTypeEnum, JournalWorkFromHomeTypeEnum
from apps.journal.models import Journal
from main.graphql.context import Info
from utils.strawberry.enums import enum_display_field, enum_field
from utils.strawberry.types import string_field

from .models import User


@type_scope(ApiTokenScope.USER_READ)
@strawberry.interface
class UserBaseType:
    # NOTE: Can't use strawberry.auto on interface
    # Field tags are required because UserMeType (ScopeTag.ROOT) implements this interface.
    id: strawberry.ID = strawberry.field(metadata=field_scope(ScopeTag.NO_SCOPE))
    first_name = string_field(User.first_name, metadata=field_scope(ScopeTag.NO_SCOPE))
    last_name = string_field(User.last_name, metadata=field_scope(ScopeTag.NO_SCOPE))

    @strawberry.field(metadata=field_scope(ScopeTag.NO_SCOPE))
    def display_name(self, user: strawberry.Parent[User]) -> str:
        return User.get_display_name(user.pk, user.display_name)

    display_picture = string_field(User.display_picture, metadata=field_scope(ScopeTag.NO_SCOPE))

    department = enum_field(User.department, metadata=field_scope(ScopeTag.NO_SCOPE))
    department_display = enum_display_field(User.department, metadata=field_scope(ScopeTag.NO_SCOPE))

    @strawberry.field(metadata=field_scope(ApiTokenScope.JOURNAL_READ))
    async def leave_today(
        self,
        user: strawberry.Parent[User],
        info: Info,
    ) -> JournalLeaveTypeEnum | None:  # type: ignore[reportInvalidTypeForm]
        return await info.context.dl.journal.load_user_leave_today.load(user.pk)

    @strawberry.field(metadata=field_scope(ApiTokenScope.JOURNAL_READ))
    async def work_from_home_today(
        self,
        user: strawberry.Parent[User],
        info: Info,
    ) -> JournalWorkFromHomeTypeEnum | None:  # type: ignore[reportInvalidTypeForm]
        return await info.context.dl.journal.load_user_work_from_home_today.load(user.pk)


PEOPLE_CONTEXT = field_scope(ApiTokenScope.PEOPLE_CONTEXT_READ)


def can_view_context(viewer, user: User) -> bool:
    """The person themself, and people with the permission to view other users' context."""
    return viewer.is_authenticated and (viewer.pk == user.pk or viewer.has_perm("user.view_user_context"))


def context_field(name: str):
    """A context text field of the user: None for viewers who may not see it, and for an empty value."""

    async def resolver(root: strawberry.Parent[User], info: Info) -> str | None:
        viewer = info.context.request.user
        allowed = await sync_to_async(can_view_context)(viewer, root)
        return (getattr(root, name) or None) if allowed else None

    resolver.__name__ = name
    return strawberry.field(resolver=resolver, metadata=PEOPLE_CONTEXT)


@type_scope(ApiTokenScope.USER_READ)
@strawberry_django.type(User)
class UserType(UserBaseType):
    is_active: strawberry.auto
    joined_on: strawberry.auto
    left_on: strawberry.auto

    slack_user_id = string_field(User.slack_user_id)
    github_username = string_field(User.github_username)  # type: ignore[reportArgumentType]

    @strawberry.field(description="Day and month of the birthday, as MM-DD")
    def birthday(self, user: strawberry.Parent[User]) -> str | None:
        return user.birthday and f"{user.birthday:%m-%d}"

    focus_areas = context_field("focus_areas")
    skills = context_field("skills")
    growing_into = context_field("growing_into")
    responsibilities = context_field("responsibilities")
    notes = context_field("notes")


@type_scope(ScopeTag.ROOT)
@strawberry_django.type(User)
class UserMeType(UserBaseType):
    id: strawberry.ID = strawberry_django.field(metadata=field_scope(ScopeTag.NO_SCOPE))
    email: strawberry.auto = strawberry_django.field(metadata=field_scope(ScopeTag.NO_SCOPE))
    is_staff: strawberry.auto = strawberry_django.field(metadata=field_scope(ScopeTag.NO_SCOPE))
    is_superuser: strawberry.auto = strawberry_django.field(metadata=field_scope(ScopeTag.NO_SCOPE))

    focus_areas = context_field("focus_areas")
    skills = context_field("skills")
    growing_into = context_field("growing_into")
    responsibilities = context_field("responsibilities")
    notes = context_field("notes")

    @strawberry.field(metadata=field_scope(ApiTokenScope.JOURNAL_READ, ApiTokenScope.EVENT_READ))
    async def my_last_working_date(self) -> datetime.date:
        recent_leaves_dates = list(Journal.as_leave_qs(recent_only=True).values_list("date", flat=True).distinct())
        return await Event.aget_last_working_date(
            now_date=timezone.now().date(),
            skip_dates=recent_leaves_dates,
        )

    @strawberry.field(metadata=field_scope(ScopeTag.SESSION_ONLY))
    async def login_expire(self, info: Info) -> datetime.datetime | None:
        return await sync_to_async(get_login_expire)(info.context.request)
