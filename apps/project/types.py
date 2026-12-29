import strawberry
import strawberry_django
from django.db import models
from django.utils import timezone

from apps.api_token.scopes import ApiTokenScope, field_scope, type_scope
from apps.common.models import Event
from apps.common.types import UserResourceTypeMixin
from main.graphql.context import Info
from utils.common import get_queryset_for_model
from utils.strawberry.enums import enum_display_field, enum_field
from utils.strawberry.types import string_field

from .models import Client, Contractor, Deadline, Project, ProjectRepository, ProjectSlackChannel

CONTEXT = field_scope(ApiTokenScope.CONTEXT_READ)


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(Client)
class ClientType(UserResourceTypeMixin):
    id: strawberry.ID
    is_internal: strawberry.auto

    name = string_field(Client.name)
    slug = string_field(Client.slug)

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
@strawberry_django.type(ProjectRepository)
class ProjectRepositoryType(UserResourceTypeMixin):
    id: strawberry.ID
    project_id: strawberry.ID
    is_active: strawberry.auto

    url = string_field(ProjectRepository.url)
    purpose = enum_field(ProjectRepository.purpose)
    purpose_display = enum_display_field(ProjectRepository.purpose)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(ProjectRepository, queryset)


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(ProjectSlackChannel)
class ProjectSlackChannelType(UserResourceTypeMixin):
    id: strawberry.ID
    project_id: strawberry.ID

    channel_id = string_field(ProjectSlackChannel.channel_id)
    purpose = enum_field(ProjectSlackChannel.purpose)
    purpose_display = enum_display_field(ProjectSlackChannel.purpose)

    @staticmethod
    def get_queryset(_, queryset: models.QuerySet | None, info: Info):
        return get_queryset_for_model(ProjectSlackChannel, queryset)


@type_scope(ApiTokenScope.PROJECT_READ)
@strawberry_django.type(Project)
class ProjectType(UserResourceTypeMixin):
    id: strawberry.ID
    logo: strawberry.auto
    logo_hd: strawberry.auto
    slide_order: strawberry.auto
    project_client_id: strawberry.ID
    contractor_id: strawberry.ID
    tech_lead_id: strawberry.ID | None
    project_manager_id: strawberry.ID | None

    name = string_field(Project.name)
    short_name = string_field(Project.short_name)
    slug = string_field(Project.slug)
    description = string_field(Project.description)

    stack = string_field(Project.stack, metadata=CONTEXT)
    docs_url = string_field(Project.docs_url, metadata=CONTEXT)
    conventions = string_field(Project.conventions, metadata=CONTEXT)
    client_roles = string_field(Project.client_roles, metadata=CONTEXT)
    risks = string_field(Project.risks, metadata=CONTEXT)
    notes = string_field(Project.notes, metadata=CONTEXT)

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

    @strawberry_django.field(
        description=(
            "Actual hours of the project's contracts. Leaves out archived, proposed, lost and catch-all contracts; "
            "null when none of the others has actual hours"
        ),
    )
    async def total_actual_hours(self, root: strawberry.Parent[Project], info: Info) -> float | None:
        return (await info.context.dl.track.load_project_hours.load(root.pk)).actual

    @strawberry_django.field(description="Adjusted hours of the contracts that `totalActualHours` counts")
    async def total_adjusted_hours(self, root: strawberry.Parent[Project], info: Info) -> float | None:
        return (await info.context.dl.track.load_project_hours.load(root.pk)).adjusted

    @strawberry_django.field(
        description="Number of contracts that `totalActualHours` would count, but that have no actual hours yet",
    )
    async def contracts_without_hours(self, root: strawberry.Parent[Project], info: Info) -> int:
        return (await info.context.dl.track.load_project_hours.load(root.pk)).contracts_without_hours

    @strawberry_django.field(description="Repositories of the project, active ones first")
    async def repositories(self, root: strawberry.Parent[Project], info: Info) -> list[ProjectRepositoryType]:
        return await info.context.dl.project.load_repositories.load(root.id)

    @strawberry_django.field(description="Slack channels of the project, at most one for each purpose")
    async def slack_channels(self, root: strawberry.Parent[Project], info: Info) -> list[ProjectSlackChannelType]:
        return await info.context.dl.project.load_slack_channels.load(root.id)
