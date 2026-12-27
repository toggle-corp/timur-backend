"""
Rules shared by the records that have an event in Google Calendar: events and deadlines.
"""

import functools
import logging
import typing

from django.db import transaction

from apps.common.tasks import (
    GoogleCalendarEventDelete,
    publish_google_calendar_task,
    queue_google_calendar_deletes,
    sync_change_batch_with_google_calendar,
)
from apps.track.models import ChangeBatch, ChangeBatchItem
from apps.user.models import User

from .base import Action, BuiltItem, ChangeHandler, ItemInput, RestoreSources

logger = logging.getLogger(__name__)


class GoogleCalendarChangeHandlerMixin(ChangeHandler):
    """
    Apply calls no Google API: it marks the rows it saves as pending. After the transaction commits, a worker task
    syncs these rows, and one task deletes the Google Calendar events of the deleted rows, whose ids the delete items
    store. Each task is queued by a commit callback of its own, in one attempt with short broker timeouts, and a
    failure to queue it is logged, so the others still run and the request doesn't wait for a broker that is down
    """

    @typing.override
    def restore_snapshot(self, instance) -> dict:
        return {**super().restore_snapshot(instance), "googleCalendarEventId": instance.google_calendar_event_id}

    @typing.override
    def prepare_restore(self, item: ItemInput, instance, values: dict, sources: RestoreSources, actor: User):
        super().prepare_restore(item, instance, values, sources, actor)
        # The delete removed the Google Calendar event, so the sync creates a new one
        instance.google_calendar_event_id = None
        instance.google_calendar_html_link = None

    @typing.override
    def save(self, instance, action: int, actor: User):
        instance.google_calendar_sync_status = type(instance).GoogleCalendarSyncStatus.PENDING
        super().save(instance, action, actor)

    @typing.override
    def write(self, built: list[BuiltItem], items: list[ChangeBatchItem], actor: User):
        super().write(built, items, actor)
        synced_ids = sorted(item.instance.pk for item in built if item.input.action != Action.DELETE)
        deleted_events = [
            GoogleCalendarEventDelete(
                kind=ChangeBatch.Kind(self.kind).name,
                target_id=typing.cast("int", item.input.target_id),
                google_calendar_event_id=item.before["googleCalendarEventId"],
            )
            for item in built
            if item.input.action == Action.DELETE and item.before and item.before.get("googleCalendarEventId")
        ]
        if synced_ids:
            transaction.on_commit(functools.partial(queue_google_calendar_sync, self.model._meta.label, synced_ids))
        if deleted_events:
            transaction.on_commit(functools.partial(queue_google_calendar_deletes, items[0].batch_id, deleted_events))


def queue_google_calendar_sync(model_label: str, synced_ids: list[int]):
    """
    Queue the task that syncs the saved rows. Rows that it doesn't sync stay pending, and the
    `google_calendar sync-timur-data` command syncs them
    """
    try:
        publish_google_calendar_task(sync_change_batch_with_google_calendar, args=(model_label, synced_ids))
    except Exception:
        logger.exception("Failed to queue the google calendar sync of %s %s", model_label, synced_ids)
