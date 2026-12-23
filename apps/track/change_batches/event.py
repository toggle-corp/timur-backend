"""
Bulk changes to events and holidays, for users who can manage events.
"""

import typing

from django.db import transaction

from apps.api_token.scopes import ApiTokenScope
from apps.common.models import MANAGE_EVENTS_PERM, Event
from apps.track.models import ChangeBatch, ChangeBatchItem
from apps.track.permissions import EVENT_PERMISSION_MESSAGE
from apps.track.serializers import EventBatchCreateSerializer, EventBatchUpdateSerializer
from apps.user.models import User

from .base import Action, BuiltItem, register
from .google_calendar import GoogleCalendarChangeHandlerMixin
from .resource import UserResourceChangeHandler


class EventChangeHandler(GoogleCalendarChangeHandlerMixin, UserResourceChangeHandler):
    kind = ChangeBatch.Kind.EVENT
    model = Event
    label = "event"
    permission = MANAGE_EVENTS_PERM
    permission_message = EVENT_PERMISSION_MESSAGE
    write_scope = ApiTokenScope.EVENT_WRITE
    create_serializer_class = EventBatchCreateSerializer
    update_serializer_class = EventBatchUpdateSerializer
    item_actions = {"create": Action.CREATE, "update": Action.UPDATE, "delete": Action.DELETE, "restore": Action.RESTORE}
    input_fields = {
        "name": "name",
        "description": "description",
        "type": "type",
        "startDate": "start_date",
        "endDate": "end_date",
        "clientId": "client_id",
    }
    # The serializer checks the client id, and the batch sets the users on apply
    clean_exclude = ("client_id", "created_by", "modified_by")
    client_id_used_message = "An event with this client id already exists."
    # `write` reloads the event dates cache once the transaction commits, in a commit callback of its own
    save_kwargs = {"reload_cache": False}

    @typing.override
    def snapshot(self, instance: Event) -> dict:
        return {
            "name": instance.name,
            "description": instance.description,
            "type": Event.Type(instance.type).name,
            "startDate": instance.start_date.isoformat(),
            "endDate": instance.end_date.isoformat(),
            "clientId": instance.client_id,
        }

    @typing.override
    def snapshot_to_input(self, values: dict, keys: typing.Iterable[str]) -> dict:
        data = super().snapshot_to_input(values, keys)
        if "type" in data:
            data["type"] = Event.Type[data["type"]].value
        return data

    @typing.override
    def write(self, built: list[BuiltItem], items: list[ChangeBatchItem], actor: User):
        # Registered before the Google Calendar callbacks, so it runs first
        transaction.on_commit(Event.reload_cache, robust=True)
        super().write(built, items, actor)


event_handler = register(EventChangeHandler())
