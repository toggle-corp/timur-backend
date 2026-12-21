"""
Rules shared by the records that are a `UserResource` with a unique `client_id`.
"""

import typing

from django.utils import timezone

from apps.common.models import UserResource
from apps.user.models import User

from .base import Action, ChangeHandler, ItemInput, RestoreSources


class UserResourceChangeHandler(ChangeHandler):
    """
    Apply sets `created_by` and `modified_by` to the actor. A restore keeps the original creator and creation time
    """

    client_id_unique_in_db = True

    @typing.override
    def restore_snapshot(self, instance: UserResource) -> dict:
        return {"createdBy": str(instance.created_by_id), "createdAt": instance.created_at.isoformat()}

    @typing.override
    def restore_defaults(self, actor: User) -> dict:
        return {**super().restore_defaults(actor), "createdBy": str(actor.pk), "createdAt": timezone.now().isoformat()}

    @typing.override
    def prepare_restore(self, item: ItemInput, instance, values: dict, sources: RestoreSources, actor: User):
        super().prepare_restore(item, instance, values, sources, actor)
        # A creator who no longer exists is replaced by the actor
        created_by_id = int(values["createdBy"])
        instance.created_by_id = created_by_id if created_by_id in sources.existing_user_ids else actor.pk

    @typing.override
    def save(self, instance: UserResource, action: int, actor: User):
        if action == Action.CREATE:
            instance.created_by = actor
        instance.modified_by = actor
        super().save(instance, action, actor)
