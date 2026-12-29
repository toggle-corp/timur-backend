import datetime
import typing

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.slack_availability.processor import AvailabilityProcessor
from apps.slack_availability.retry import (
    FailedThread,
    find_failed_threads,
    find_threads_without_runs,
    retry_failed_thread,
)
from apps.slack_availability.tasks import notify_slack_availability_run
from main import config
from utils.slack import TimurSlack

DEFAULT_SINCE = datetime.timedelta(hours=24)


def parse_since(value: str | None) -> datetime.datetime:
    if value is None:
        return timezone.now() - DEFAULT_SINCE
    try:
        since = datetime.datetime.fromisoformat(value)
    except ValueError as e:
        raise CommandError(f"--since is not an ISO 8601 date or datetime: {value}") from e
    return timezone.make_aware(since) if timezone.is_naive(since) else since


class Command(BaseCommand):
    help = "List Slack availability threads whose processing failed, and with --send, process them again"

    @typing.override
    def add_arguments(self, parser):
        parser.add_argument(
            "--since",
            help="ISO 8601 date or datetime, in the app timezone when it has no offset (default: 24 hours ago)",
        )
        parser.add_argument(
            "--send",
            action="store_true",
            help="Process the READY threads, update journals and reply in Slack. Without it, nothing changes",
        )
        parser.add_argument(
            "--thread",
            type=int,
            action="append",
            metavar="ID",
            help="With --send, process only this listed thread, even on HOLD. Can be repeated",
        )

    @typing.override
    def handle(self, *_, **options):
        since = parse_since(options["since"])
        send: bool = options["send"]
        thread_ids: set[int] = set(options["thread"] or [])

        if send and not config.SlackAvailability.load_config().is_live:
            raise CommandError("--send needs SLACK_AVAILABILITY_MODE=live")

        failed_threads = find_failed_threads(since)
        self.list_threads(failed_threads, since)

        unknown_ids = thread_ids - {failed_thread.thread.pk for failed_thread in failed_threads}
        if unknown_ids:
            raise CommandError(f"Not in the list of failed threads: {', '.join(map(str, sorted(unknown_ids)))}")

        if not send:
            self.stdout.write("Nothing changed. Use --send to process the READY threads")
            return

        processor = AvailabilityProcessor(TimurSlack())
        for failed_thread in failed_threads:
            is_selected = failed_thread.thread.pk in thread_ids if thread_ids else not failed_thread.is_held
            if is_selected:
                self.retry(processor, failed_thread)

    def list_threads(self, failed_threads: list[FailedThread], since: datetime.datetime):
        self.stdout.write(f"{len(failed_threads)} failed threads since {timezone.localtime(since).isoformat()}")
        for failed_thread in failed_threads:
            thread, run = failed_thread.thread, failed_thread.last_failed_run
            line = (
                f"thread={thread.pk} run={run.pk} user={thread.user or thread.slack_user_id}"
                f" trigger={run.trigger} today={failed_thread.today}"
            )
            if failed_thread.is_held:
                self.stdout.write(self.style.WARNING(f"HOLD  {line}: {'; '.join(failed_thread.holds)}"))
            else:
                self.stdout.write(f"READY {line}")

        for thread in find_threads_without_runs(since).select_related("user"):
            self.stdout.write(
                self.style.WARNING(
                    f"CHECK thread={thread.pk} user={thread.user or thread.slack_user_id}: no run, still retrying or lost",
                ),
            )

    def retry(self, processor: AvailabilityProcessor, failed_thread: FailedThread):
        thread = failed_thread.thread
        try:
            run = retry_failed_thread(processor, failed_thread)
        except Exception as e:
            raise CommandError(
                f"thread={thread.pk} failed, nothing is recorded for it and the threads after it did not run: {e!r}",
            ) from e

        if run is None:
            self.stdout.write(
                self.style.WARNING(f"thread={thread.pk} skipped: its message is not in Slack, or is not from the user"),
            )
            return

        changes = ", ".join(f"{change['date']} {change['action']}" for change in run.planned_changes.get("changes", []))
        self.stdout.write(
            self.style.SUCCESS(f"thread={thread.pk} run={run.pk} {run.get_status_display()}: {changes or 'no changes'}"),
        )
        try:
            processor.notify(run)
        except Exception as e:
            self.stdout.write(
                self.style.WARNING(f"thread={thread.pk} run={run.pk} is saved, queueing its Slack reply again: {e!r}"),
            )
            notify_slack_availability_run.delay(run.pk)
