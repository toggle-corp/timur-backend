import contextlib
import hashlib
import logging
import typing

import httplib2
from celery import Task, shared_task
from django.apps import apps
from django.db import connection, models, transaction
from google.auth.exceptions import TransportError as GoogleTransportError
from googleapiclient.errors import HttpError as GoogleHttpError

from apps.common.models import Event
from apps.common.utils.google_calendar import GoogleCalendar
from apps.project.models import Deadline

logger = logging.getLogger(__name__)


def sync_with_google_calendar(timur_obj: Event | Deadline, force_update=False):
    TimurModel = type(timur_obj)
    if not force_update and timur_obj.google_calendar_sync_status == TimurModel.GoogleCalendarSyncStatus.SUCCESS:
        logger.warning("Skip google calendar sync.. Already SUCCESS")
        return

    try:
        gc = GoogleCalendar()
        if timur_obj.google_calendar_event_id is None:
            gc.add_event(timur_obj)
        else:
            gc.update_event(timur_obj)
    except Exception:
        logger.error(
            "Failed to sync %s (%s) with google calendar",
            TimurModel.__name__,
            timur_obj.pk,
            exc_info=True,
        )


def delete_from_google_calendar(timur_obj: Event | Deadline):
    TimurModel = type(timur_obj)
    try:
        GoogleCalendar().delete_event(timur_obj)
    except Exception:
        logger.error(
            "Failed to delete %s (%s) from google calendar",
            TimurModel.__name__,
            timur_obj.pk,
            exc_info=True,
        )


GOOGLE_EVENT_GONE_STATUSES = (404, 410)
GOOGLE_DELETE_RETRY_ERRORS = (GoogleHttpError, GoogleTransportError, httplib2.HttpLib2Error, OSError)


class ChangeBatchGoogleCalendarDeleteTask(Task):
    """
    Logs a Google Calendar delete that failed for good: after its last retry, or on an error that isn't retried
    """

    @typing.override
    def on_failure(self, exc, task_id, args, kwargs, einfo):
        logger.error(
            "Failed to delete google calendar event %s of %s %s deleted by change batch %s",
            kwargs.get("google_calendar_event_id"),
            kwargs.get("kind"),
            kwargs.get("target_id"),
            kwargs.get("batch_id"),
            exc_info=(type(exc), exc, exc.__traceback__),
        )


@shared_task(
    base=ChangeBatchGoogleCalendarDeleteTask,
    autoretry_for=GOOGLE_DELETE_RETRY_ERRORS,
    max_retries=5,
    retry_backoff=30,
    retry_backoff_max=900,
)
def delete_change_batch_google_calendar_event(
    *,
    batch_id: int,
    kind: str,
    target_id: int,
    google_calendar_event_id: str,
):
    """
    Delete the Google Calendar event of a row that a change batch deleted. Only the delete item's `before` holds the
    event id, so a failed delete is retried with exponential backoff. An event that Google reports as gone (404, 410)
    counts as deleted
    """
    try:
        GoogleCalendar().delete_event_by_id(google_calendar_event_id)
    except GoogleHttpError as error:
        if error.status_code not in GOOGLE_EVENT_GONE_STATUSES:
            raise
        logger.info(
            "Google calendar event %s of %s %s deleted by change batch %s is already gone",
            google_calendar_event_id,
            kind,
            target_id,
            batch_id,
        )


# Seconds before a row that needs another sync is synced again
CHANGE_BATCH_SYNC_RETRY_DELAY = 30
CHANGE_BATCH_SYNC_MAX_ATTEMPTS = 5


def google_calendar_sync_lock_key(model: type[models.Model], pk: int) -> int:
    digest = hashlib.blake2b(f"{model._meta.label}:{pk}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


@contextlib.contextmanager
def google_calendar_sync_lock(model: type[models.Model], pk: int) -> typing.Iterator[bool]:
    """
    Session advisory lock on the Google Calendar sync of one row, yielding whether it was taken. It holds no
    transaction or row lock, so it can stay held during the Google calls. Closing the connection releases it too
    """
    key = google_calendar_sync_lock_key(model, pk)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
        locked = cursor.fetchone()[0]
    try:
        yield locked
    finally:
        if locked:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [key])


def sync_change_batch_row(gc: GoogleCalendar, model: type[Event] | type[Deadline], pk: int) -> bool:
    """
    Sync one row with Google Calendar. Returns False when the row needs another sync: another worker syncs it, or it
    changed during the Google calls.

    The advisory lock keeps one worker per row, so two workers never both create an event for a row without one. The
    row is read, and written back, in short transactions that lock it, and no lock but the advisory lock is held during
    the Google calls. The event id and link are always stored, so a later sync updates the event instead of creating
    another. The sync status is only set when `modified_at` is still the one read before the Google calls: otherwise
    the event holds older values, and the row stays pending
    """
    with google_calendar_sync_lock(model, pk) as locked:
        if not locked:
            return False
        with transaction.atomic():
            timur_obj = model.objects.select_for_update().filter(pk=pk).first()
        if timur_obj is None or timur_obj.google_calendar_sync_status == model.GoogleCalendarSyncStatus.SUCCESS:
            return True
        version = timur_obj.modified_at

        calendar_event = None
        created = False
        status = model.GoogleCalendarSyncStatus.SUCCESS
        try:
            if timur_obj.google_calendar_event_id:
                calendar_event = gc.update_remote_event(timur_obj)
            if calendar_event is None:
                calendar_event = gc.insert_remote_event(timur_obj)
                created = True
        except GoogleHttpError:
            logger.error("Google calendar rejected the sync of %s (%s)", model.__name__, pk, exc_info=True)
            status = model.GoogleCalendarSyncStatus.FAILURE
        except Exception:
            # The row stays pending, and the `google_calendar sync-timur-data` command syncs it
            logger.error("Failed to sync %s (%s) with google calendar", model.__name__, pk, exc_info=True)
            return True

        with transaction.atomic():
            current = model.objects.select_for_update().filter(pk=pk).first()
            if current is None:
                # A batch deleted the row during the sync, and its delete task only knows the event id stored before
                if created and calendar_event is not None:
                    delete_created_event(gc, model, pk, calendar_event.get("id"))
                return True
            unchanged = current.modified_at == version
            fields: dict[str, typing.Any] = {}
            if calendar_event is not None:
                fields["google_calendar_event_id"] = calendar_event.get("id")
                fields["google_calendar_html_link"] = calendar_event.get("htmlLink")
            if unchanged:
                fields["google_calendar_sync_status"] = status
            if fields:
                # A queryset update leaves `modified_at` as it is
                model.objects.filter(pk=pk).update(**fields)
        return unchanged


def delete_created_event(gc: GoogleCalendar, model: type[models.Model], pk: int, google_calendar_event_id: str | None):
    if not google_calendar_event_id:
        return
    try:
        gc.delete_event_by_id(google_calendar_event_id)
    except Exception:
        logger.error(
            "Failed to delete google calendar event %s created for %s (%s), which was deleted during the sync",
            google_calendar_event_id,
            model.__name__,
            pk,
            exc_info=True,
        )


@shared_task
def sync_change_batch_with_google_calendar(model_label: str, synced_ids: list[int], attempt: int = 1):
    """
    Sync the events or deadlines that an applied change batch created, updated or restored: create the Google event of
    a row that has none, and update it otherwise. A row that another worker syncs, or that changed during its sync, is
    synced again by a new task, up to `CHANGE_BATCH_SYNC_MAX_ATTEMPTS` tasks. A row that fails to sync stays unsynced,
    and the `google_calendar sync-timur-data` command syncs it again
    """
    model = typing.cast("type[Event] | type[Deadline]", apps.get_model(model_label))
    try:
        gc = GoogleCalendar()
    except Exception:
        logger.error("Failed to sync %s %s with google calendar", model_label, synced_ids, exc_info=True)
        return
    retry_ids = [pk for pk in sorted(synced_ids) if not sync_change_batch_row(gc, model, pk)]
    if not retry_ids:
        return
    if attempt >= CHANGE_BATCH_SYNC_MAX_ATTEMPTS:
        logger.warning(
            "Gave up syncing %s %s with google calendar after %s attempts, the rows stay pending",
            model_label,
            retry_ids,
            attempt,
        )
        return
    typing.cast("Task", sync_change_batch_with_google_calendar).apply_async(
        args=(model_label, retry_ids),
        kwargs={"attempt": attempt + 1},
        countdown=CHANGE_BATCH_SYNC_RETRY_DELAY,
    )


def sync_event_with_google_calendar(event: Event, force_update=False):
    return sync_with_google_calendar(event, force_update=force_update)


def delete_event_from_google_calendar(event: Event):
    return delete_from_google_calendar(event)
