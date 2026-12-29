"""
Bulk changes to tasks, for users who can manage tasks.
"""

import typing

from apps.api_token.scopes import ApiTokenScope
from apps.project.models import ProjectRepository
from apps.track.models import MANAGE_TASKS_PERM, ChangeBatch, Task
from apps.track.permissions import TASK_PERMISSION_MESSAGE
from apps.track.serializers import TaskBatchCreateSerializer, TaskBatchRestoreSerializer, TaskBatchUpdateSerializer
from apps.user.models import User

from .archivable import ArchivableChangeHandler
from .base import ItemInput, RestoreSources, register


class TaskChangeHandler(ArchivableChangeHandler):
    kind = ChangeBatch.Kind.TASK
    model = Task
    label = "task"
    permission = MANAGE_TASKS_PERM
    permission_message = TASK_PERMISSION_MESSAGE
    write_scope = ApiTokenScope.TASK_WRITE
    create_serializer_class = TaskBatchCreateSerializer
    update_serializer_class = TaskBatchUpdateSerializer
    restore_serializer_class = TaskBatchRestoreSerializer
    input_fields = {
        "name": "name",
        "contract": "contract",
        "estimatedHours": "estimated_hours",
        "epicCode": "epic_code",
        "clientId": "client_id",
    }
    # The serializer checks these, and the batch sets the users on apply
    clean_exclude = ("contract", "client_id", "created_by", "modified_by")
    client_id_used_message = "A task with this client id already exists."
    parent_field = "contract"
    parent_label = "contract"

    @typing.override
    def snapshot(self, instance: Task) -> dict:
        return {
            "name": instance.name,
            "contract": str(instance.contract_id),
            "estimatedHours": instance.estimated_hours,
            "epicCode": instance.epic_code,
            "isArchived": instance.is_archived,
            "clientId": instance.client_id,
        }

    @typing.override
    def restore_snapshot(self, instance: Task) -> dict:
        repository = str(instance.repository_id) if instance.repository_id is not None else None
        return {**super().restore_snapshot(instance), "repository": repository}

    @typing.override
    def prepare_restore(self, item: ItemInput, instance: Task, values: dict, sources: RestoreSources, actor: User):
        """
        The task comes back without its repository when that was deleted, or is not of the contract's project
        """
        super().prepare_restore(item, instance, values, sources, actor)
        if values.get("repository") is not None:
            instance.repository = ProjectRepository.objects.filter(
                pk=int(values["repository"]),
                project=instance.contract.project_id,
            ).first()


task_handler = register(TaskChangeHandler())
