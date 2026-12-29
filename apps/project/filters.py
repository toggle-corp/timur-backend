import strawberry
import strawberry_django

from utils.strawberry.filters import PkFilterInput

from .models import Client, Contractor, Deadline, Project


@strawberry_django.filters.filter(Client, lookups=True)
class ClientFilter:
    id: strawberry.auto
    name: strawberry.auto


@strawberry_django.filters.filter(Contractor, lookups=True)
class ContractorFilter:
    id: strawberry.auto
    name: strawberry.auto


@strawberry_django.filters.filter(Project, lookups=True)
class ProjectFilter:
    id: strawberry.auto
    project_client: PkFilterInput | None
    contractor: PkFilterInput | None


@strawberry_django.filters.filter(Deadline, lookups=True)
class DeadlineFilter:
    id: strawberry.auto
    end_date: strawberry.auto
    is_archived: strawberry.auto
