import datetime
import io
import typing
from unittest import mock

import pytest
from django.core import management
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from apps.journal.factories import JournalFactory
from apps.journal.models import Journal, JournalAvailabilityHistory
from apps.slack_availability.factories import SlackAvailabilityRunFactory, SlackAvailabilityThreadFactory
from apps.slack_availability.models import SlackAvailabilityRun, SlackAvailabilityThread
from apps.slack_availability.parsers import AvailabilityParserError
from apps.slack_availability.processor import AvailabilityProcessor
from apps.slack_availability.retry import find_failed_threads, find_threads_without_runs
from apps.slack_availability.structs import AvailabilityRange, Half
from apps.user.factories import UserFactory
from apps.user.models import User
from main.tests import TestCase

from . import (
    APPLIED,
    AVAILABILITY_SETTINGS,
    CHANNEL_ID,
    FAILED,
    FakeParser,
    FakeSlack,
    next_monday,
    slack_message,
    ts_at,
)

COMMAND = "slack_availability_retry_failed"
COMMAND_MODULE = f"apps.slack_availability.management.commands.{COMMAND}"
Status = SlackAvailabilityRun.Status
Trigger = SlackAvailabilityRun.Trigger
Source = JournalAvailabilityHistory.Source


@override_settings(**AVAILABILITY_SETTINGS)
class TestSlackAvailabilityRetryFailed(TestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.user = UserFactory.create(slack_user_id="U-AUTHOR")
        cls.other_user = UserFactory.create(slack_user_id="U-OTHER")
        cls.monday = next_monday()
        cls.tuesday = cls.monday + datetime.timedelta(days=1)

    @typing.override
    def setUp(self):
        super().setUp()
        self.slack = FakeSlack()
        self.parser = FakeParser(ranges=[AvailabilityRange(self.monday, self.monday, leave=Half.FULL)])
        for target, new in (
            ("TimurSlack", lambda: self.slack),
            (
                "AvailabilityProcessor",
                lambda slack: AvailabilityProcessor(slack, parser_factory=lambda: self.parser),
            ),
        ):
            patcher = mock.patch(f"{COMMAND_MODULE}.{target}", new)
            patcher.start()
            self.addCleanup(patcher.stop)

    def create_thread(self, user: User | None = None, **kwargs) -> SlackAvailabilityThread:
        user = user or self.user
        ts = ts_at(self.monday, 9, len(self.slack.threads))
        self.slack.threads[ts] = [slack_message(user.slack_user_id or "", "Leave today", ts)]
        return SlackAvailabilityThreadFactory.create(
            channel_id=CHANNEL_ID,
            thread_ts=ts,
            slack_user_id=user.slack_user_id,
            user=user,
            **kwargs,
        )

    def create_run(
        self,
        thread: SlackAvailabilityThread,
        status: int = Status.FAILED,
        *,
        hours_ago: float = 1,
        **kwargs,
    ) -> SlackAvailabilityRun:
        run = SlackAvailabilityRunFactory.create(
            **{"thread": thread, "status": status, "today": self.monday, "trigger_ts": thread.thread_ts, **kwargs},
        )
        # created_at is auto_now_add
        run.created_at = timezone.now() - datetime.timedelta(hours=hours_ago)
        run.save(update_fields=("created_at",))
        return run

    def clear_journal(self, user: User, source: int, **after):
        journal = JournalFactory.create(user=user, date=self.monday)
        JournalAvailabilityHistory.objects.create(
            journal=journal,
            leave_type_before=Journal.LeaveType.FULL,
            source=source,
            **after,
        )

    def call(self, *args: str) -> str:
        stdout = io.StringIO()
        management.call_command(COMMAND, *args, stdout=stdout)
        return stdout.getvalue()

    def since(self) -> datetime.datetime:
        return timezone.now() - datetime.timedelta(hours=24)

    def failed_thread_ids(self) -> list[int]:
        return [failed_thread.thread.pk for failed_thread in find_failed_threads(self.since())]

    def holds(self, thread: SlackAvailabilityThread) -> list[str]:
        [holds] = [
            failed_thread.holds for failed_thread in find_failed_threads(self.since()) if failed_thread.thread == thread
        ]
        return holds

    def assert_nothing_ran(self):
        assert self.parser.calls == []
        assert self.slack.posted == []
        assert not Journal.objects.exists()

    # Listing

    def test_list_changes_nothing(self):
        thread = self.create_thread()
        run = self.create_run(thread)

        output = self.call()

        assert f"READY thread={thread.pk} run={run.pk} user={self.user} trigger=message today={self.monday}" in output
        assert "Nothing changed" in output
        self.assert_nothing_ran()
        assert SlackAvailabilityRun.objects.count() == 1

    @override_settings(SLACK_AVAILABILITY_MODE="off")
    def test_list_works_in_any_mode(self):
        thread = self.create_thread()
        self.create_run(thread)
        assert f"READY thread={thread.pk} " in self.call()

    def test_any_error_counts(self):
        threads = [self.create_thread(), self.create_thread()]
        self.create_run(threads[0], error="AvailabilityParserError('Ollama request failed')")
        self.create_run(threads[1], error="AvailabilityParserError('Invalid confidence')")
        assert self.failed_thread_ids() == [thread.pk for thread in threads]

    def test_ignored_threads(self):
        self.create_run(self.create_thread(), trigger=Trigger.DELETE)
        self.create_run(self.create_thread(is_deleted=True))
        self.create_run(self.create_thread(), status=Status.APPLIED)
        assert self.failed_thread_ids() == []

    def test_recovered_thread_is_skipped(self):
        thread = self.create_thread()
        self.create_run(thread)
        self.create_run(thread, status=Status.NO_CHANGE)
        assert self.failed_thread_ids() == []

    def test_delete_run_does_not_recover_a_thread(self):
        thread = self.create_thread()
        self.create_run(thread)
        self.create_run(thread, status=Status.NO_CHANGE, trigger=Trigger.DELETE, today=self.tuesday)
        assert self.failed_thread_ids() == [thread.pk]
        assert self.holds(thread) == []

    def test_failure_after_a_run_that_worked(self):
        thread = self.create_thread()
        self.create_run(thread, status=Status.APPLIED)
        self.create_run(thread, trigger=Trigger.REPLY)
        assert self.holds(thread) == []

    def test_threads_without_runs(self):
        lost = self.create_thread()
        old = self.create_thread()
        SlackAvailabilityThread.objects.filter(pk=old.pk).update(created_at=timezone.now() - datetime.timedelta(hours=25))
        self.create_thread(is_deleted=True)
        self.create_run(self.create_thread(), status=Status.APPLIED)

        assert list(find_threads_without_runs(self.since())) == [lost]
        output = self.call("--send")
        assert output.count("CHECK") == 1
        assert f"CHECK thread={lost.pk} user={self.user}: no run" in output
        self.assert_nothing_ran()

    # --since

    def test_since_default(self):
        recent, old = self.create_thread(), self.create_thread()
        self.create_run(recent, hours_ago=23)
        self.create_run(old, hours_ago=25)

        output = self.call()
        assert f"thread={recent.pk} " in output
        assert f"thread={old.pk} " not in output
        assert f"thread={old.pk} " in self.call("--since", (timezone.now() - datetime.timedelta(hours=26)).isoformat())

    @override_settings(TIME_ZONE="Asia/Kathmandu")
    def test_since_formats(self):
        before, after = self.create_thread(), self.create_thread()
        # 2026-01-10 00:00 in Kathmandu is 2026-01-09 18:15 UTC
        for thread, minute in ((before, 14), (after, 16)):
            run = self.create_run(thread)
            run.created_at = datetime.datetime(2026, 1, 9, 18, minute, tzinfo=datetime.UTC)
            run.save(update_fields=("created_at",))

        for since in ("2026-01-10", "2026-01-10T00:00", "2026-01-09T18:15:00Z", "2026-01-10T00:00:00+05:45"):
            with self.subTest(since=since):
                output = self.call("--since", since)
                assert f"thread={after.pk} " in output
                assert f"thread={before.pk} " not in output

    def test_since_invalid(self):
        for since in ("yesterday", "2026-13-01", ""):
            with self.subTest(since=since), pytest.raises(CommandError, match="--since"):
                self.call(f"--since={since}")

    # Holds

    def test_hold_later_run_on_a_later_day(self):
        thread = self.create_thread()
        self.create_run(thread)
        self.create_run(thread, status=Status.NO_CHANGE, trigger=Trigger.REPLY, today=self.tuesday)
        assert self.holds(thread) == [f"a later run worked, but {self.monday} may be missing"]

    def test_hold_failed_on_several_days(self):
        thread = self.create_thread()
        self.create_run(thread)
        self.create_run(thread, trigger=Trigger.REPLY, today=self.tuesday)
        assert self.holds(thread) == [f"failed on several days, {self.monday} to {self.tuesday}"]

    def test_hold_newer_run_in_another_thread(self):
        thread, newer = self.create_thread(), self.create_thread()
        self.create_run(newer, status=Status.APPLIED, hours_ago=3)
        self.create_run(thread, hours_ago=2)
        # Older, failed, deleted-message and other users' runs don't hold the thread
        self.create_run(newer, hours_ago=1)
        self.create_run(newer, status=Status.NO_CHANGE, trigger=Trigger.DELETE, hours_ago=1)
        self.create_run(self.create_thread(self.other_user), status=Status.APPLIED, hours_ago=1)
        assert self.holds(thread) == []

        self.create_run(newer, status=Status.APPLIED, hours_ago=1)
        assert self.holds(thread) == [
            f"the user has newer runs in threads [{newer.pk}], this thread would win over them",
        ]

    def test_hold_days_cleared_by_hand(self):
        for source in (Source.MANUAL, Source.ADMIN):
            with self.subTest(source=source):
                user = UserFactory.create(slack_user_id=f"U-CLEARED-{source}")
                thread = self.create_thread(user)
                self.create_run(thread)
                self.clear_journal(user, source)
                assert self.holds(thread) == [f"days cleared by hand since: {self.monday}"]

    def test_other_journal_changes_do_not_hold(self):
        thread = self.create_thread()
        self.create_run(thread)
        self.clear_journal(self.other_user, Source.MANUAL)
        self.clear_journal(self.user, Source.SLACK_TIMUR)
        journal = Journal.objects.get(user=self.user)
        for after in ({"leave_type_after": Journal.LeaveType.FULL}, {"wfh_type_after": Journal.WorkFromHomeType.FULL}):
            JournalAvailabilityHistory.objects.create(journal=journal, source=Source.MANUAL, **after)
        cleared_before = JournalAvailabilityHistory.objects.create(journal=journal, source=Source.MANUAL)
        JournalAvailabilityHistory.objects.filter(pk=cleared_before.pk).update(
            created_at=timezone.now() - datetime.timedelta(hours=2),
        )
        assert self.holds(thread) == []

    # --send

    def test_send(self):
        thread = self.create_thread()
        failed_run = self.create_run(thread)
        self.slack.reactions.append((thread.thread_ts, FAILED))

        output = self.call("--send")

        run = thread.runs.exclude(pk=failed_run.pk).get()
        assert run.status == Status.APPLIED
        assert f"thread={thread.pk} run={run.pk} Applied: {self.monday} add" in output
        assert Journal.objects.get(user=self.user).date == self.monday
        assert len(self.slack.posted) == 1
        assert self.slack.reactions == [(thread.thread_ts, APPLIED)]

        # The thread is no longer listed
        assert f"thread={thread.pk} " not in self.call("--send")
        assert len(self.slack.posted) == 1

    def test_send_event(self):
        thread = self.create_thread()
        reply_ts = ts_at(self.tuesday, 10)
        self.create_run(thread)
        self.create_run(thread, trigger=Trigger.EDIT, trigger_ts=reply_ts, today=self.tuesday)

        with mock.patch.object(AvailabilityProcessor, "process", return_value=None) as process_mock:
            self.call("--send", "--thread", str(thread.pk))

        event = process_mock.call_args.args[0]
        assert event.trigger == Trigger.EDIT
        assert event.trigger_ts == reply_ts
        assert event.channel_id == CHANNEL_ID
        assert event.thread_ts == thread.thread_ts
        assert event.slack_user_id == "U-AUTHOR"
        assert float(event.event_ts) == float(ts_at(self.monday, 12))

    def test_send_oldest_failure_first(self):
        first, second = self.create_thread(), self.create_thread()
        self.create_run(second, trigger=Trigger.EDIT)
        self.create_run(first)

        self.call("--send")

        assert [messages[0].ts for messages, *_ in self.parser.calls] == [second.thread_ts, first.thread_ts]
        assert {today for _, today, _ in self.parser.calls} == {self.monday}

    def test_send_leaves_held_threads(self):
        held, ready = self.create_thread(), self.create_thread(self.other_user)
        self.create_run(held)
        self.create_run(held, today=self.tuesday)
        self.create_run(ready)

        output = self.call("--send")

        assert f"HOLD  thread={held.pk} " in output
        assert [messages[0].ts for messages, *_ in self.parser.calls] == [ready.thread_ts]

    def test_send_selected_threads(self):
        held, ready, other = self.create_thread(), self.create_thread(self.other_user), self.create_thread()
        self.create_run(held)
        self.create_run(held, today=self.tuesday)
        self.create_run(ready)
        self.create_run(other)

        self.call("--send", "--thread", str(ready.pk), "--thread", str(held.pk))

        # A held thread runs as of its earliest failed day
        assert [(messages[0].ts, today) for messages, today, _ in self.parser.calls] == [
            (held.thread_ts, self.monday),
            (ready.thread_ts, self.monday),
        ]
        assert self.failed_thread_ids() == [other.pk]

    def test_thread_without_send_only_lists(self):
        thread = self.create_thread()
        self.create_run(thread)
        assert "Nothing changed" in self.call("--thread", str(thread.pk))
        self.assert_nothing_ran()

    def test_unknown_thread(self):
        thread, recovered = self.create_thread(), self.create_thread()
        self.create_run(thread)
        self.create_run(recovered, status=Status.APPLIED)

        with pytest.raises(CommandError, match=f"Not in the list of failed threads: {recovered.pk}$"):
            self.call("--send", "--thread", str(thread.pk), "--thread", str(recovered.pk))
        self.assert_nothing_ran()

    def test_send_needs_live_mode(self):
        self.create_run(self.create_thread())
        for mode in ("off", "shadow"):
            with (
                self.subTest(mode=mode),
                override_settings(SLACK_AVAILABILITY_MODE=mode),
                pytest.raises(CommandError, match="SLACK_AVAILABILITY_MODE"),
            ):
                self.call("--send")
        self.assert_nothing_ran()

    def test_process_error_stops_the_command(self):
        first, second = self.create_thread(), self.create_thread()
        self.create_run(first)
        self.create_run(second)

        with (
            mock.patch.object(self.parser, "parse", side_effect=AvailabilityParserError("Ollama is down")) as parse_mock,
            pytest.raises(CommandError, match=f"thread={first.pk} failed.*Ollama is down"),
        ):
            self.call("--send")

        parse_mock.assert_called_once()
        assert SlackAvailabilityRun.objects.count() == 2
        assert self.failed_thread_ids() == [first.pk, second.pk]
        self.assert_nothing_ran()

    @mock.patch(f"{COMMAND_MODULE}.notify_slack_availability_run")
    def test_notify_error_is_queued(self, notify_task_mock):
        first, second = self.create_thread(), self.create_thread(self.other_user)
        self.create_run(first)
        self.create_run(second)

        with mock.patch.object(self.slack, "send_slack_message", side_effect=RuntimeError("Slack is down")):
            output = self.call("--send")

        # The threads after it still run
        runs = list(SlackAvailabilityRun.objects.filter(status=Status.APPLIED).order_by("id"))
        assert [run.thread_id for run in runs] == [first.pk, second.pk]
        assert notify_task_mock.delay.call_args_list == [mock.call(run.pk) for run in runs]
        assert output.count("Slack is down") == 2
        assert Journal.objects.count() == 2

    def test_message_not_in_slack(self):
        missing, ready = self.create_thread(), self.create_thread(self.other_user)
        self.create_run(missing)
        self.create_run(ready)
        self.slack.threads[missing.thread_ts] = []

        output = self.call("--send")

        assert f"thread={missing.pk} skipped" in output
        assert [messages[0].ts for messages, *_ in self.parser.calls] == [ready.thread_ts]
