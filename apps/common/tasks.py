import contextlib
import hashlib
import logging
import typing

import httplib2
from celery import Task, current_app, shared_task
from django.apps import apps
from django.db import connection, models, transaction
from google.auth.exceptions import RefreshError as GoogleRefreshError
from google.auth.exceptions import TransportError as GoogleTransportError
from googleapiclient.errors import HttpError as GoogleHttpError

from apps.common.models import Event
from apps.common.utils.google_calendar import GOOGLE_EVENT_GONE_STATUSES, GoogleCalendar, google_calendar_row_event_id
from apps.project.models import Deadline

logger = logging.getLogger(__name__)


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


# A `RefreshError` is a failed token refresh: a token endpoint that is down for a while, or credentials that are
# revoked. Both are retried, and a delete that still fails after the last retry is logged with its ids
GOOGLE_DELETE_RETRY_ERRORS = (
    GoogleHttpError,
    GoogleTransportError,
    GoogleRefreshError,
    httplib2.HttpLib2Error,
    OSError,
)
# A failed delete is tried again up to this many times, with exponential backoff in seconds
GOOGLE_DELETE_MAX_RETRIES = 5
GOOGLE_DELETE_RETRY_BACKOFF = 30
GOOGLE_DELETE_RETRY_BACKOFF_MAX = 900

# Seconds that queueing a Google Calendar task waits for the broker
GOOGLE_CALENDAR_PUBLISH_TIMEOUT = 3

# Change batch kinds that have a Google Calendar event
GOOGLE_CALENDAR_MODELS_BY_KIND: dict[str, type[Event] | type[Deadline]] = {"EVENT": Event, "DEADLINE": Deadline}
GOOGLE_CALENDAR_KINDS_BY_MODEL = {model: kind for kind, model in GOOGLE_CALENDAR_MODELS_BY_KIND.items()}


class GoogleCalendarEventDelete(typing.TypedDict):
    kind: str
    target_id: int
    google_calendar_event_id: str


def publish_google_calendar_task(
    task: typing.Any,
    *,
    args: tuple = (),
    kwargs: dict | None = None,
    countdown: int | None = None,
):
    """
    Queue a Google Calendar task in one attempt, with short broker timeouts, so a broker that is down or hangs fails
    the call within seconds instead of blocking the web request or worker that queues it. Raises the broker's error.
    The tasks ignore their results, so queueing one doesn't wait for the result backend either
    """
    timeout = GOOGLE_CALENDAR_PUBLISH_TIMEOUT
    with current_app.connection_for_write(
        connect_timeout=timeout,
        transport_options={"socket_timeout": timeout, "socket_connect_timeout": timeout, "max_retries": 0},
    ) as broker:
        options: dict[str, typing.Any] = {"connection": broker, "retry": False, "countdown": countdown}
        typing.cast("Task", task).apply_async(args=args, kwargs=kwargs, **options)


def google_calendar_delete_source(batch_id: int | None) -> str:
    return "deleted during its sync" if batch_id is None else f"deleted by change batch {batch_id}"


def log_failed_google_calendar_delete(batch_id: int | None, event: GoogleCalendarEventDelete, **kwargs):
    logger.error(
        "Failed to delete google calendar event %s of %s %s %s",
        event["google_calendar_event_id"],
        event["kind"],
        event["target_id"],
        google_calendar_delete_source(batch_id),
        **kwargs,
    )


def queue_google_calendar_deletes(
    batch_id: int | None,
    events: list[GoogleCalendarEventDelete],
    *,
    attempt: int = 1,
    countdown: int | None = None,
):
    """
    Queue one task that deletes the Google Calendar events of deleted rows. A failure to queue it is logged, with the
    ids of each event, and not raised
    """
    if not events:
        return
    try:
        publish_google_calendar_task(
            delete_google_calendar_events,
            kwargs={"batch_id": batch_id, "events": events, "attempt": attempt},
            countdown=countdown,
        )
    except Exception:
        for index, event in enumerate(events):
            logger.error(
                "Failed to queue the delete of google calendar event %s of %s %s %s",
                event["google_calendar_event_id"],
                event["kind"],
                event["target_id"],
                google_calendar_delete_source(batch_id),
                exc_info=index == 0,
            )


class GoogleCalendarDeleteTask(Task):
    """
    Logs each delete of a task that fails on an error that the task doesn't handle
    """

    @typing.override
    def on_failure(self, exc, task_id, args, kwargs, einfo):
        for event in kwargs.get("events", []):
            log_failed_google_calendar_delete(
                kwargs.get("batch_id"),
                event,
                exc_info=(type(exc), exc, exc.__traceback__),
            )


# The Google Calendar tasks are acknowledged once they end, so a task whose worker dies is run again. Running one again
# is safe: a sync skips synced rows and inserts with the row's own event id, and a delete counts a gone event as deleted
@shared_task(base=GoogleCalendarDeleteTask, ignore_result=True, acks_late=True, reject_on_worker_lost=True)
def delete_google_calendar_events(
    *,
    batch_id: int | None,
    events: list[GoogleCalendarEventDelete],
    attempt: int = 1,
):
    """
    Delete the Google Calendar events of deleted rows: rows that the change batch `batch_id` deleted, or, with no
    batch, rows deleted during their own sync. Only the delete item's `before`, or the sync, knows the event id, so
    `sync-timur-data` can't retry these deletes. Each event is deleted on its own: the events whose delete fails are
    deleted again by a new task, with exponential backoff, up to `GOOGLE_DELETE_MAX_RETRIES` times, and are logged
    with their ids after that. An event that Google reports as gone (404, 410) counts as deleted
    """
    try:
        gc = GoogleCalendar()
    except Exception:
        for event in events:
            log_failed_google_calendar_delete(batch_id, event, exc_info=True)
        return
    retry_events: list[GoogleCalendarEventDelete] = []
    errors: dict[int, BaseException] = {}
    for event in events:
        try:
            if not delete_google_calendar_event(gc, batch_id, event):
                retry_events.append(event)
        except GOOGLE_DELETE_RETRY_ERRORS as error:
            logger.warning(
                "Failed to delete google calendar event %s of %s %s %s, it is tried again",
                event["google_calendar_event_id"],
                event["kind"],
                event["target_id"],
                google_calendar_delete_source(batch_id),
                exc_info=True,
            )
            errors[len(retry_events)] = error
            retry_events.append(event)
        except Exception:
            log_failed_google_calendar_delete(batch_id, event, exc_info=True)
    if not retry_events:
        return
    if attempt > GOOGLE_DELETE_MAX_RETRIES:
        for index, event in enumerate(retry_events):
            error = errors.get(index)
            log_failed_google_calendar_delete(
                batch_id,
                event,
                exc_info=(type(error), error, error.__traceback__) if error else None,
            )
        return
    queue_google_calendar_deletes(
        batch_id,
        retry_events,
        attempt=attempt + 1,
        countdown=min(GOOGLE_DELETE_RETRY_BACKOFF * 2 ** (attempt - 1), GOOGLE_DELETE_RETRY_BACKOFF_MAX),
    )


def delete_google_calendar_event(gc: GoogleCalendar, batch_id: int | None, event: GoogleCalendarEventDelete) -> bool:
    """
    Delete one Google Calendar event of a deleted row, holding the row's sync lock. Returns False when a sync of the
    row holds the lock: that sync checks the row again once its Google calls end, and the delete is tried again later.

    A row restored with its pk has the same event id as before its delete, and its sync takes that event back, so the
    event of a row that exists again is kept
    """
    model = GOOGLE_CALENDAR_MODELS_BY_KIND.get(event["kind"])
    google_calendar_event_id = event["google_calendar_event_id"]
    with contextlib.ExitStack() as stack:
        if model is not None:
            if not stack.enter_context(google_calendar_sync_lock(model, event["target_id"])):
                return False
            if (
                google_calendar_event_id == google_calendar_row_event_id(model, event["target_id"])
                and model.objects.filter(pk=event["target_id"]).exists()
            ):
                logger.info(
                    "Kept google calendar event %s of %s %s %s: the row is restored",
                    google_calendar_event_id,
                    event["kind"],
                    event["target_id"],
                    google_calendar_delete_source(batch_id),
                )
                return True
        try:
            gc.delete_event_by_id(google_calendar_event_id)
        except GoogleHttpError as error:
            if error.status_code not in GOOGLE_EVENT_GONE_STATUSES:
                raise
            logger.info(
                "Google calendar event %s of %s %s %s is already gone",
                google_calendar_event_id,
                event["kind"],
                event["target_id"],
                google_calendar_delete_source(batch_id),
            )
    return True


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


def sync_google_calendar_row(
    gc: GoogleCalendar,
    model: type[Event] | type[Deadline],
    pk: int,
    *,
    force: bool = False,
) -> bool:
    """
    Sync one row with Google Calendar. Every sync of a row goes through here: the change batch task, the admin and the
    `google_calendar sync-timur-data` command. Returns False when the row needs another sync: another worker syncs it,
    or it changed during the Google calls. A synced row is skipped unless `force` is set, and so is a deleted row.

    The advisory lock keeps one worker per row, so two workers never both create an event for a row without one, and
    a delete task waits for the sync. The row is read, and written back, in short transactions that lock it, and no
    lock but the advisory lock is held during the Google calls.

    The event id and link are stored when the row still has the event id read before the Google calls, so a later sync
    updates the event instead of creating another. The sync status is only set when the row's event id and
    `modified_at` are unchanged: otherwise the event holds older values, or isn't the row's event any more, and the row
    is set back to pending for another sync. A row deleted during the sync gets the events that the sync touched
    deleted by the retrying delete task
    """
    cleanup: list[GoogleCalendarEventDelete] = []
    done = True
    with google_calendar_sync_lock(model, pk) as locked:
        if not locked:
            return False
        with transaction.atomic():
            timur_obj = model.objects.select_for_update().filter(pk=pk).first()
        if timur_obj is None:
            return True
        if not force and timur_obj.google_calendar_sync_status == model.GoogleCalendarSyncStatus.SUCCESS:
            return True
        version = timur_obj.modified_at
        read_event_id = timur_obj.google_calendar_event_id
        row_event_id = google_calendar_row_event_id(model, pk)

        calendar_event = None
        inserted = False
        status = model.GoogleCalendarSyncStatus.SUCCESS
        answered = True
        try:
            if read_event_id:
                calendar_event = gc.update_remote_event(timur_obj)
            if calendar_event is None:
                inserted = True
                calendar_event = gc.insert_remote_event(timur_obj)
        except GoogleHttpError:
            logger.error("Google calendar rejected the sync of %s (%s)", model.__name__, pk, exc_info=True)
            status = model.GoogleCalendarSyncStatus.FAILURE
        except Exception:
            # Google's answer is unknown, the row stays pending, and the `google_calendar sync-timur-data` command
            # syncs it. A repeated insert finds the event that Google may have created, by the row's event id
            logger.error("Failed to sync %s (%s) with google calendar", model.__name__, pk, exc_info=True)
            answered = False

        kind = GOOGLE_CALENDAR_KINDS_BY_MODEL[model]
        with transaction.atomic():
            current = model.objects.select_for_update().filter(pk=pk).first()
            if current is None:
                # A batch deleted the row during the sync. Its delete task only knows the event id read before the
                # Google calls, and may have run before them, so every event that this sync touched is deleted again
                touched = [calendar_event.get("id") if calendar_event else None, row_event_id if inserted else None]
                cleanup = [
                    {"kind": kind, "target_id": pk, "google_calendar_event_id": event_id}
                    for event_id in dict.fromkeys(touched)
                    if event_id
                ]
            elif answered:
                same_event = current.google_calendar_event_id == read_event_id
                done = same_event and current.modified_at == version
                fields: dict[str, typing.Any] = {
                    # The row lock keeps `current` the latest version of the row until this update
                    "google_calendar_sync_status": status if done else model.GoogleCalendarSyncStatus.PENDING,
                }
                event_id = calendar_event.get("id") if calendar_event else None
                if calendar_event is not None and same_event:
                    fields["google_calendar_event_id"] = event_id
                    fields["google_calendar_html_link"] = calendar_event.get("htmlLink")
                elif event_id and inserted and event_id != row_event_id:
                    # A restore or `reset-timur-data` changed the row's event id during the sync. The row's next sync
                    # finds an event with the row's own id, but not this one
                    cleanup = [{"kind": kind, "target_id": pk, "google_calendar_event_id": event_id}]
                # A queryset update leaves `modified_at` as it is
                model.objects.filter(pk=pk).update(**fields)
    # Queued once the lock is released, so the delete task doesn't find it held
    queue_google_calendar_deletes(None, cleanup)
    return done


@shared_task(ignore_result=True, acks_late=True, reject_on_worker_lost=True)
def sync_change_batch_with_google_calendar(model_label: str, synced_ids: list[int], attempt: int = 1):
    """
    Sync the events or deadlines that an applied change batch created, updated or restored, or that the admin or the
    `google_calendar sync-timur-data` command left for another sync: create the Google event of a row that has none,
    and update it otherwise. A row that another worker syncs, or that changed during its sync, is synced again by a new
    task, up to `CHANGE_BATCH_SYNC_MAX_ATTEMPTS` tasks. A row that fails to sync stays unsynced, and the
    `google_calendar sync-timur-data` command syncs it again
    """
    model = typing.cast("type[Event] | type[Deadline]", apps.get_model(model_label))
    try:
        gc = GoogleCalendar()
    except Exception:
        logger.error("Failed to sync %s %s with google calendar", model_label, synced_ids, exc_info=True)
        return
    retry_ids = [pk for pk in sorted(synced_ids) if not sync_google_calendar_row(gc, model, pk)]
    queue_google_calendar_sync_retry(model, retry_ids, attempt)


def queue_google_calendar_sync_retry(model: type[Event] | type[Deadline], retry_ids: list[int], attempt: int):
    """
    Queue a sync task, `CHANGE_BATCH_SYNC_RETRY_DELAY` seconds later, for the rows that need another sync after
    `attempt` syncs. Only a row that another worker syncs or that changed during its sync needs one, so the syncs end
    once the row stops changing, and after `CHANGE_BATCH_SYNC_MAX_ATTEMPTS` syncs at most
    """
    if not retry_ids:
        return
    model_label = model._meta.label
    if attempt >= CHANGE_BATCH_SYNC_MAX_ATTEMPTS:
        logger.warning(
            "Gave up syncing %s %s with google calendar after %s attempts, the rows stay pending",
            model_label,
            retry_ids,
            attempt,
        )
        return
    try:
        publish_google_calendar_task(
            sync_change_batch_with_google_calendar,
            args=(model_label, retry_ids),
            kwargs={"attempt": attempt + 1},
            countdown=CHANGE_BATCH_SYNC_RETRY_DELAY,
        )
    except Exception:
        logger.exception("Failed to queue the google calendar sync of %s %s, the rows stay pending", model_label, retry_ids)


def sync_rows_with_google_calendar(model: type[Event] | type[Deadline], pks: list[int]):
    """
    Sync the rows with Google Calendar in this process, as the admin does after a save commits. A row that needs
    another sync gets a sync task
    """
    try:
        gc = GoogleCalendar()
    except Exception:
        logger.error("Failed to sync %s %s with google calendar", model._meta.label, pks, exc_info=True)
        return
    retry_ids = [pk for pk in pks if not sync_google_calendar_row(gc, model, pk)]
    queue_google_calendar_sync_retry(model, retry_ids, attempt=1)


def delete_event_from_google_calendar(event: Event):
    return delete_from_google_calendar(event)
