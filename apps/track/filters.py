import strawberry
import strawberry_django
from django.db import models
from django.utils import timezone

from apps.api_token.scopes import ApiTokenScope, check_token_scopes
from apps.user.enums import UserDepartmentTypeEnum
from main.graphql.context import Info
from utils.strawberry.filters import PkFilterInput

from .enums import (
    ChangeBatchItemActionEnum,
    ChangeBatchKindEnum,
    ChangeBatchStateEnum,
    TimeEntryDateFilterEnum,
    TimeEntryStatusEnum,
    TimeEntryTypeEnum,
)
from .models import ChangeBatch, ChangeBatchItem, Contract, Task, TimeEntry


@strawberry_django.filters.filter(Contract, lookups=True)
class ContractFilter:
    id: strawberry.auto
    project_id: strawberry.auto
    is_archived: strawberry.auto


@strawberry_django.filters.filter(Task, lookups=True)
class TaskFilter:
    id: strawberry.auto
    contract_id: strawberry.auto
    is_archived: strawberry.auto
    epic_code: strawberry.auto

    @strawberry_django.filter_field
    def project(
        self,
        queryset: models.QuerySet,
        value: strawberry.ID,
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}contract__project": value})


@strawberry_django.filters.filter(TimeEntry, lookups=True)
class TimeEntryFilter:
    id: strawberry.auto
    date: strawberry.auto
    duration: strawberry.auto
    description: strawberry.auto

    @strawberry_django.filter_field
    def date_gte(
        self,
        queryset: models.QuerySet,
        value: TimeEntryDateFilterEnum,  # type: ignore[reportInvalidTypeForm]
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        _value = TimeEntryDateFilterEnum.resolve_value(value)
        return queryset, models.Q(**{f"{prefix}date__gte": _value})

    @strawberry_django.filter_field
    def date_lte(
        self,
        queryset: models.QuerySet,
        value: TimeEntryDateFilterEnum,  # type: ignore[reportInvalidTypeForm]
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        _value = TimeEntryDateFilterEnum.resolve_value(value)
        return queryset, models.Q(**{f"{prefix}date__lte": _value})

    @strawberry_django.filter_field
    def users(
        self,
        queryset: models.QuerySet,
        value: list[strawberry.ID],  # type: ignore[reportInvalidTypeForm]
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}user__in": value})

    @strawberry_django.filter_field
    def types(
        self,
        queryset: models.QuerySet,
        value: list[TimeEntryTypeEnum],  # type: ignore[reportInvalidTypeForm]
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}type__in": value})

    @strawberry_django.filter_field
    def statuses(
        self,
        queryset: models.QuerySet,
        value: list[TimeEntryStatusEnum],  # type: ignore[reportInvalidTypeForm]
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}status__in": value})

    @strawberry_django.filter_field(description="Task of the entries. Tokens need project:read.")
    def task(
        self,
        info: Info,
        queryset: models.QuerySet,
        value: PkFilterInput,
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        check_token_scopes(info, ApiTokenScope.PROJECT_READ)
        return queryset, models.Q(**{f"{prefix}task": value.pk})

    @strawberry_django.filter_field(description="Project of the entries' tasks. Tokens need project:read.")
    def project(
        self,
        info: Info,
        queryset: models.QuerySet,
        value: strawberry.ID,
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        check_token_scopes(info, ApiTokenScope.PROJECT_READ)
        return queryset, models.Q(**{f"{prefix}task__contract__project": value})

    @strawberry_django.filter_field(description="Contract of the entries' tasks. Tokens need project:read.")
    def contract(
        self,
        info: Info,
        queryset: models.QuerySet,
        value: strawberry.ID,
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        check_token_scopes(info, ApiTokenScope.PROJECT_READ)
        return queryset, models.Q(**{f"{prefix}task__contract": value})

    @strawberry_django.filter_field(description="Projects of the entries' tasks. Tokens need project:read.")
    def projects(
        self,
        info: Info,
        queryset: models.QuerySet,
        value: list[strawberry.ID],
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        check_token_scopes(info, ApiTokenScope.PROJECT_READ)
        return queryset, models.Q(**{f"{prefix}task__contract__project__in": value})

    @strawberry_django.filter_field(description="Contracts of the entries' tasks. Tokens need project:read.")
    def contracts(
        self,
        info: Info,
        queryset: models.QuerySet,
        value: list[strawberry.ID],
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        check_token_scopes(info, ApiTokenScope.PROJECT_READ)
        return queryset, models.Q(**{f"{prefix}task__contract__in": value})

    @strawberry_django.filter_field(description="Tasks of the entries. Tokens need project:read.")
    def tasks(
        self,
        info: Info,
        queryset: models.QuerySet,
        value: list[strawberry.ID],
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        check_token_scopes(info, ApiTokenScope.PROJECT_READ)
        return queryset, models.Q(**{f"{prefix}task__in": value})

    @strawberry_django.filter_field(description="Departments of the entries' users. Tokens need user:read.")
    def departments(
        self,
        info: Info,
        queryset: models.QuerySet,
        value: list[UserDepartmentTypeEnum],  # type: ignore[reportInvalidTypeForm]
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        check_token_scopes(info, ApiTokenScope.USER_READ)
        return queryset, models.Q(**{f"{prefix}user__department__in": value})

    @strawberry_django.filter_field(description="Clients of the entries' projects. Tokens need project:read.")
    def clients(
        self,
        info: Info,
        queryset: models.QuerySet,
        value: list[strawberry.ID],
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        check_token_scopes(info, ApiTokenScope.PROJECT_READ)
        return queryset, models.Q(**{f"{prefix}task__contract__project__project_client__in": value})

    @strawberry_django.filter_field(description="ISO weekdays of the entries' dates: 1 (Monday) to 7 (Sunday)")
    def weekdays(
        self,
        queryset: models.QuerySet,
        value: list[int],
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}date__iso_week_day__in": value})

    @strawberry_django.filter_field
    def is_billable(
        self,
        queryset: models.QuerySet,
        value: bool,
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}is_billable": value})


@strawberry_django.filters.filter(ChangeBatch, lookups=True)
class ChangeBatchFilter:
    id: strawberry.auto
    created_at: strawberry.auto

    @strawberry_django.filter_field
    def kind(
        self,
        queryset: models.QuerySet,
        value: ChangeBatchKindEnum,  # type: ignore[reportInvalidTypeForm]
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}kind": value})

    @strawberry_django.filter_field
    def actors(
        self,
        queryset: models.QuerySet,
        value: list[strawberry.ID],
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}actor__in": value})

    @strawberry_django.filter_field(description="Owners of the changed time entries")
    def affected_users(
        self,
        queryset: models.QuerySet,
        value: list[strawberry.ID],
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        items = ChangeBatchItem.objects.filter(batch=models.OuterRef(f"{prefix}pk"), user__in=value)
        return queryset, models.Q(models.Exists(items))

    @strawberry_django.filter_field
    def states(
        self,
        queryset: models.QuerySet,
        value: list[ChangeBatchStateEnum],  # type: ignore[reportInvalidTypeForm]
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        # A planned batch past its expiry counts as expired
        State = ChangeBatch.State
        expired_planned = models.Q(
            **{
                f"{prefix}state": State.PLANNED,
                f"{prefix}created_at__lte": timezone.now() - ChangeBatch.EXPIRES_AFTER,
            },
        )
        q = models.Q(**{f"{prefix}pk__in": []})
        for state in value:
            if state == State.PLANNED:
                q |= models.Q(**{f"{prefix}state": State.PLANNED}) & ~expired_planned
            elif state == State.EXPIRED:
                q |= models.Q(**{f"{prefix}state": State.EXPIRED}) | expired_planned
            else:
                q |= models.Q(**{f"{prefix}state": state})
        return queryset, q


@strawberry_django.filters.filter(ChangeBatchItem, lookups=True)
class ChangeBatchItemFilter:
    @strawberry_django.filter_field
    def batch(
        self,
        queryset: models.QuerySet,
        value: strawberry.ID,
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}batch": value})

    @strawberry_django.filter_field(description="Kind of the changed record, the batch's kind except for follow-on items")
    def kind(
        self,
        queryset: models.QuerySet,
        value: ChangeBatchKindEnum,  # type: ignore[reportInvalidTypeForm]
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}kind": value})

    @strawberry_django.filter_field(description="Owner of the time entry")
    def user(
        self,
        queryset: models.QuerySet,
        value: strawberry.ID,
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}user": value})

    @strawberry_django.filter_field
    def action(
        self,
        queryset: models.QuerySet,
        value: ChangeBatchItemActionEnum,  # type: ignore[reportInvalidTypeForm]
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}action": value})

    @strawberry_django.filter_field(description="Id of the changed record. Combine with kind.")
    def target_id(
        self,
        queryset: models.QuerySet,
        value: strawberry.ID,
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        return queryset, models.Q(**{f"{prefix}target_id": value})

    @strawberry_django.filter_field(
        description="True for the delete items of applied batches that no applied restore item re-created yet",
    )
    def restorable(
        self,
        queryset: models.QuerySet,
        value: bool,
        prefix: str,
    ) -> tuple[models.QuerySet, models.Q]:
        applied_restores = ChangeBatchItem.objects.filter(
            restores_item=models.OuterRef(f"{prefix}pk"),
            batch__state=ChangeBatch.State.APPLIED,
        )
        q = models.Q(
            **{f"{prefix}action": ChangeBatchItem.Action.DELETE, f"{prefix}batch__state": ChangeBatch.State.APPLIED},
        ) & ~models.Q(models.Exists(applied_restores))
        return queryset, q if value else ~q
