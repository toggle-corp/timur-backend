import strawberry
import strawberry_django
from django.db import models
from django.utils import timezone

from apps.api_token.scopes import ApiTokenScope, type_scope
from apps.common.models import Event
from apps.common.types import UserResourceTypeMixin
from main.graphql.context import Info
from utils.common import get_queryset_for_model
from utils.strawberry.types import string_field

from .models import Client, Contractor, Deadline, Project


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(Client)
class ClientType(UserResourceTypeMixin):
    id: strawberry.ID

    name = string_field(Client.name)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(Client, queryset)


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(Contractor)
class ContractorType(UserResourceTypeMixin):
    id: strawberry.ID

    name = string_field(Contractor.name)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(Contractor, queryset)


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(Deadline)
class DeadlineType(UserResourceTypeMixin):
    id: strawberry.ID
    start_date: strawberry.auto
    end_date: strawberry.auto
    is_external: strawberry.auto
    is_archived: strawberry.auto
    client_id: strawberry.ID

    name = string_field(Deadline.name)
    description = string_field(Deadline.description)
    project_id: strawberry.ID
    contract_id: strawberry.ID | None

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(Deadline, queryset)

    @strawberry_django.field
    async def display_name(self, root: strawberry.Parent[Deadline], info: Info) -> str:
        return await info.context.dl.project.load_deadline_display_name.load(root.pk)

    @strawberry_django.field
    async def total_days(self, root: strawberry.Parent[Deadline]) -> int:
        return await Event.aget_working_days_count(root.start_date, root.end_date)

    @strawberry_django.field
    async def used_days(self, root: strawberry.Parent[Deadline]) -> int:
        return await Event.aget_working_days_count(root.start_date, timezone.now().date())

    @strawberry_django.field(deprecation_reason="Use total_days - used_days instead")
    async def remaining_days(self, root: strawberry.Parent[Deadline]) -> int:
        total_days = await Event.aget_working_days_count(root.start_date, root.end_date)
        used_days = await Event.aget_working_days_count(root.start_date, timezone.now().date())
        return total_days - used_days


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(Project)
class ProjectType(UserResourceTypeMixin):
    id: strawberry.ID
    logo: strawberry.auto
    logo_hd: strawberry.auto
    slide_order: strawberry.auto
    project_client_id: strawberry.ID
    contractor_id: strawberry.ID

    name = string_field(Project.name)
    short_name = string_field(Project.short_name)
    description = string_field(Project.description)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(Project, queryset)

    @strawberry_django.field
    async def project_client(self, root: strawberry.Parent[Project], info: Info) -> ClientType:
        return await info.context.dl.project.load_client.load(root.project_client_id)

    @strawberry_django.field
    async def contractor(self, root: strawberry.Parent[Project], info: Info) -> ContractorType:
        return await info.context.dl.project.load_contractor.load(root.contractor_id)

    @strawberry_django.field
    async def deadlines(self, root: strawberry.Parent[Project], info: Info) -> list[DeadlineType]:
        return await info.context.dl.project.load_deadlines.load(root.id)
