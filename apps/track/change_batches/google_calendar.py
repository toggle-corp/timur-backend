"""
Rules shared by the records that have an event in Google Calendar: events and deadlines.
"""

import functools
import logging
import typing

from django.db import transaction

from apps.common.tasks import delete_change_batch_google_calendar_event, sync_change_batch_with_google_calendar
from apps.track.models import ChangeBatch, ChangeBatchItem
from apps.user.models import User

from .base import Action, BuiltItem, ChangeHandler, ItemInput, RestoreSources

logger = logging.getLogger(__name__)


class GoogleCalendarChangeHandlerMixin(ChangeHandler):
    """
    Apply calls no Google API: it marks the rows it saves as pending. After the transaction commits, a worker task
    syncs these rows, and a task for each deleted row deletes its Google Calendar event, whose id the delete item stores.
    Each task is queued by a commit callback of its own that logs a failure to queue it, so the others still run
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
        items_by_index = {item.index: item for item in items}
        synced_ids = sorted(item.instance.pk for item in built if item.input.action != Action.DELETE)
        deleted_events = [
            {
                "batch_id": items_by_index[item.input.index].batch_id,
                "kind": ChangeBatch.Kind(self.kind).name,
                "target_id": item.input.target_id,
                "google_calendar_event_id": item.before["googleCalendarEventId"],
            }
            for item in built
            if item.input.action == Action.DELETE and item.before and item.before.get("googleCalendarEventId")
        ]
        if synced_ids:
            transaction.on_commit(functools.partial(queue_google_calendar_sync, self.model._meta.label, synced_ids))
        for deleted_event in deleted_events:
            transaction.on_commit(functools.partial(queue_google_calendar_delete, **deleted_event))


def queue_google_calendar_sync(model_label: str, synced_ids: list[int]):
    """
    Queue the task that syncs the saved rows. Rows that it doesn't sync stay pending, and the
    `google_calendar sync-timur-data` command syncs them
    """
    try:
        sync_change_batch_with_google_calendar.delay(model_label, synced_ids)
    except Exception:
        logger.exception("Failed to queue the google calendar sync of %s %s", model_label, synced_ids)


def queue_google_calendar_delete(*, batch_id: int, kind: str, target_id: int, google_calendar_event_id: str):
    """
    Queue the task that deletes the Google Calendar event of a deleted row, one task per event so a failed delete
    retries on its own
    """
    try:
        delete_change_batch_google_calendar_event.delay(
            batch_id=batch_id,
            kind=kind,
            target_id=target_id,
            google_calendar_event_id=google_calendar_event_id,
        )
    except Exception:
        logger.exception(
            "Failed to queue the delete of google calendar event %s of %s %s deleted by change batch %s",
            google_calendar_event_id,
            kind,
            target_id,
            batch_id,
        )
