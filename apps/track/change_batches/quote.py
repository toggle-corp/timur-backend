"""
Bulk changes to stand-up quotes, for users who can manage quotes.
"""

import datetime
import typing

from apps.api_token.scopes import ApiTokenScope
from apps.standup.models import MANAGE_QUOTES_PERM, Quote
from apps.track.models import ChangeBatch
from apps.track.permissions import QUOTE_PERMISSION_MESSAGE
from apps.track.serializers import QuoteBatchCreateSerializer, QuoteBatchUpdateSerializer
from apps.user.models import User

from .base import Action, ItemInput, RestoreSources, register
from .resource import UserResourceChangeHandler


class QuoteChangeHandler(UserResourceChangeHandler):
    kind = ChangeBatch.Kind.QUOTE
    model = Quote
    label = "quote"
    permission = MANAGE_QUOTES_PERM
    permission_message = QUOTE_PERMISSION_MESSAGE
    write_scope = ApiTokenScope.QUOTE_WRITE
    create_serializer_class = QuoteBatchCreateSerializer
    update_serializer_class = QuoteBatchUpdateSerializer
    item_actions = {"create": Action.CREATE, "update": Action.UPDATE, "delete": Action.DELETE, "restore": Action.RESTORE}
    input_fields = {
        "text": "text",
        "author": "author",
        "autoSelect": "auto_select",
        "clientId": "client_id",
    }
    # The serializer checks the client id, and the batch sets the users on apply
    clean_exclude = ("client_id", "created_by", "modified_by")
    client_id_used_message = "A quote with this client id already exists."

    @typing.override
    def snapshot(self, instance: Quote) -> dict:
        return {
            "text": instance.text,
            "author": instance.author,
            "autoSelect": instance.auto_select,
            "clientId": instance.client_id,
        }

    @typing.override
    def restore_snapshot(self, instance: Quote) -> dict:
        last_viewed = instance.last_viewed.isoformat() if instance.last_viewed else None
        return {**super().restore_snapshot(instance), "lastViewed": last_viewed}

    @typing.override
    def prepare_restore(self, item: ItemInput, instance: Quote, values: dict, sources: RestoreSources, actor: User):
        super().prepare_restore(item, instance, values, sources, actor)
        last_viewed = values.get("lastViewed")
        instance.last_viewed = datetime.datetime.fromisoformat(last_viewed) if last_viewed else None


quote_handler = register(QuoteChangeHandler())
