"""
Bulk changes to projects, for users who can manage projects. Only updates: projects are created, archived and deleted
in Django admin, and so are their repositories and Slack channels.
"""

import typing

from apps.api_token.scopes import ApiTokenScope
from apps.project.models import MANAGE_PROJECTS_PERM, Project
from apps.track.models import ChangeBatch
from apps.track.permissions import PROJECT_PERMISSION_MESSAGE
from apps.track.serializers import ProjectBatchUpdateSerializer

from .base import Action, BatchError, ItemInput, register
from .resource import UserResourceChangeHandler


class ProjectChangeHandler(UserResourceChangeHandler):
    kind = ChangeBatch.Kind.PROJECT
    model = Project
    label = "project"
    permission = MANAGE_PROJECTS_PERM
    permission_message = PROJECT_PERMISSION_MESSAGE
    write_scope = ApiTokenScope.PROJECT_WRITE
    update_serializer_class = ProjectBatchUpdateSerializer
    item_actions = {"update": Action.UPDATE}
    input_fields = {
        "name": "name",
        "shortName": "short_name",
        "slug": "slug",
        "description": "description",
        "projectClient": "project_client",
        "techLead": "tech_lead",
        "projectManager": "project_manager",
        "stack": "stack",
        "docsUrl": "docs_url",
        "conventions": "conventions",
        "clientRoles": "client_roles",
        "risks": "risks",
        "notes": "notes",
    }
    # The serializer checks the related records, and the batch sets the users on apply
    clean_exclude = ("project_client", "contractor", "tech_lead", "project_manager", "created_by", "modified_by")

    @typing.override
    def snapshot(self, instance: Project) -> dict:
        related = {"projectClient", "techLead", "projectManager"}
        values = {}
        for key, field in self.input_fields.items():
            value = getattr(instance, f"{field}_id" if key in related else field)
            values[key] = str(value) if key in related and value is not None else value
        return values

    @typing.override
    def used_client_id_keys(self, client_ids: set[str]) -> set:
        # Projects have no client id, and no batch creates them
        return set()

    @typing.override
    def check(self, item: ItemInput, instance: Project, before: dict | None) -> list[BatchError]:
        same_slug = Project.objects.filter(project_client=instance.project_client_id, slug=instance.slug)
        if instance.slug and same_slug.exclude(pk=instance.pk).exists():
            return [BatchError(item.index, "slug", ["Another project of the client has this slug."])]
        return []


project_handler = register(ProjectChangeHandler())
