import dataclasses
import datetime

from django.db import models
from django.utils import timezone

from apps.journal.models import JournalAvailabilityHistory

from .events import SlackMessageEvent
from .models import SlackAvailabilityRun, SlackAvailabilityThread
from .processor import AvailabilityProcessor

Status = SlackAvailabilityRun.Status
Trigger = SlackAvailabilityRun.Trigger


@dataclasses.dataclass(frozen=True)
class FailedThread:
    """
    A thread whose failed runs can be made up for with one new run
    """

    thread: SlackAvailabilityThread
    last_failed_run: SlackAvailabilityRun
    today: datetime.date
    """Earliest "today" of the failed runs. A run never writes days before its own "today" """
    holds: list[str]
    """Reasons to check the thread by hand before running it"""

    @property
    def is_held(self) -> bool:
        return bool(self.holds)


def find_failed_threads(since: datetime.datetime) -> list[FailedThread]:
    """
    Return the threads with failed runs since the given time that no later run made up for

    Sorted by their last failed run, oldest first. Deletes and deleted threads are ignored.
    """
    failed_runs_by_thread: dict[int, list[SlackAvailabilityRun]] = {}
    for run in (
        SlackAvailabilityRun.objects.filter(status=Status.FAILED, created_at__gte=since, thread__is_deleted=False)
        .exclude(trigger=Trigger.DELETE)
        .select_related("thread__user")
        .order_by("id")
    ):
        failed_runs_by_thread.setdefault(run.thread_id, []).append(run)

    failed_threads = [
        failed_thread
        for failed_runs in failed_runs_by_thread.values()
        if (failed_thread := _check_failed_runs(failed_runs)) is not None
    ]
    return sorted(failed_threads, key=lambda failed_thread: failed_thread.last_failed_run.pk)


def _check_failed_runs(failed_runs: list[SlackAvailabilityRun]) -> FailedThread | None:
    """
    Return the thread of the failed runs (oldest first), or None when a later run covers them
    """
    first_run, last_run = failed_runs[0], failed_runs[-1]
    thread = last_run.thread
    today = min(run.today for run in failed_runs)
    last_day = max(run.today for run in failed_runs)
    holds: list[str] = []

    latest_run = thread.runs.exclude(trigger=Trigger.DELETE).order_by("-id").first()
    if latest_run is not None and latest_run.status != Status.FAILED:
        # A run reads the whole thread, so it covers the failed ones unless its "today" is later
        if latest_run.today <= today:
            return None
        holds.append(f"a later run worked, but {today} may be missing")
    elif last_day != today:
        holds.append(f"failed on several days, {today} to {last_day}")

    newer_thread_ids = _find_newer_thread_ids(thread, first_run.created_at)
    if newer_thread_ids:
        holds.append(f"the user has newer runs in threads {newer_thread_ids}, this thread would win over them")

    cleared_dates = _find_cleared_dates(thread, first_run.created_at)
    if cleared_dates:
        holds.append(f"days cleared by hand since: {', '.join(date.isoformat() for date in cleared_dates)}")

    return FailedThread(thread=thread, last_failed_run=last_run, today=today, holds=holds)


def _find_newer_thread_ids(thread: SlackAvailabilityThread, since: datetime.datetime) -> list[int]:
    """
    Other threads of the user with a run that did not fail
    """
    thread_ids = (
        SlackAvailabilityRun.objects.filter(thread__slack_user_id=thread.slack_user_id, created_at__gt=since)
        .exclude(thread=thread)
        .exclude(status=Status.FAILED)
        .exclude(trigger=Trigger.DELETE)
        .values_list("thread_id", flat=True)
    )
    return sorted(set(thread_ids))


def _find_cleared_dates(thread: SlackAvailabilityThread, since: datetime.datetime) -> list[datetime.date]:
    """
    Journal days of the user whose leave/WFH was cleared in Timur or its admin

    An empty day is writable, so a run would set it again.
    """
    dates = JournalAvailabilityHistory.objects.filter(
        journal__user__slack_user_id=thread.slack_user_id,
        source__in=(JournalAvailabilityHistory.Source.MANUAL, JournalAvailabilityHistory.Source.ADMIN),
        leave_type_after__isnull=True,
        wfh_type_after__isnull=True,
        created_at__gt=since,
    ).values_list("journal__date", flat=True)
    return sorted(set(dates))


def find_threads_without_runs(since: datetime.datetime) -> models.QuerySet[SlackAvailabilityThread]:
    """
    Threads created since the given time that have no run: still being retried by Celery, or lost
    """
    return SlackAvailabilityThread.objects.filter(
        created_at__gte=since,
        is_deleted=False,
        runs__isnull=True,
    ).order_by("id")


def retry_failed_thread(processor: AvailabilityProcessor, failed_thread: FailedThread) -> SlackAvailabilityRun | None:
    """
    Process the thread again as of the earliest failed day, without notifying Slack about the result

    Returns None when the processor ignores the thread. Processor errors are raised and leave no run behind.
    """
    thread = failed_thread.thread
    noon = timezone.make_aware(datetime.datetime.combine(failed_thread.today, datetime.time(12)))
    return processor.process(
        SlackMessageEvent(
            trigger=Trigger(failed_thread.last_failed_run.trigger),
            channel_id=thread.channel_id,
            thread_ts=thread.thread_ts,
            slack_user_id=thread.slack_user_id,
            event_ts=str(noon.timestamp()),
            trigger_ts=failed_thread.last_failed_run.trigger_ts,
        ),
    )
