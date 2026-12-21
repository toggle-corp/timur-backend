"""
Bulk changes to tasks, for users who can manage tasks.
"""

import typing

from apps.api_token.scopes import ApiTokenScope
from apps.track.models import MANAGE_TASKS_PERM, ChangeBatch, Task
from apps.track.permissions import TASK_PERMISSION_MESSAGE
from apps.track.serializers import TaskBatchCreateSerializer, TaskBatchRestoreSerializer, TaskBatchUpdateSerializer

from .archivable import ArchivableChangeHandler
from .base import register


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
            "isArchived": instance.is_archived,
            "clientId": instance.client_id,
        }


task_handler = register(TaskChangeHandler())
