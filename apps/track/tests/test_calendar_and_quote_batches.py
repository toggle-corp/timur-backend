import base64
import contextlib
import datetime
import hashlib
import io
import itertools
import re
import signal
import socket
import threading
import time
import types
import typing
import urllib.parse
from unittest import mock

import httplib2
import pytest
from celery.app.task import Task as CeleryTask
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.db import DEFAULT_DB_ALIAS, connection, connections
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from google.auth.exceptions import RefreshError as GoogleRefreshError
from googleapiclient.errors import HttpError as GoogleHttpError

from apps.api_token.scopes import ApiTokenScope
from apps.common import tasks as common_tasks
from apps.common.factories import EventFactory
from apps.common.models import Event
from apps.common.utils.google_calendar import GoogleCalendar, GoogleServiceAccount
from apps.common.utils.google_calendar import google_calendar_row_event_id as row_event_id
from apps.project.models import Deadline, Project
from apps.standup.factories import DailyUserStandupFactory, QuoteFactory
from apps.standup.models import Quote
from apps.track.change_batches import google_calendar as google_calendar_batches
from apps.track.change_batches.deadline import deadline_handler
from apps.track.change_batches.event import event_handler
from apps.track.change_batches.quote import quote_handler
from apps.track.factories import ContractFactory
from apps.track.models import ChangeBatch, ChangeBatchItem, Contract
from apps.track.tests.test_change_batches import BATCH_RESULT, ChangeBatchTestCase, new_client_id, user_with_perms
from main import config
from main.celery import app as celery_app

S = ApiTokenScope
State = ChangeBatch.State
Action = ChangeBatchItem.Action
Pending = Event.GoogleCalendarSyncStatus.PENDING
Success = Event.GoogleCalendarSyncStatus.SUCCESS
Failure = Event.GoogleCalendarSyncStatus.FAILURE


def plan_query(kind: str) -> str:
    return f"""
        mutation ($data: {kind}BatchPlanInput!) {{
          private {{
            plan{kind}Batch(data: $data) {{ {BATCH_RESULT} }}
          }}
        }}
    """


PLAN = {name: plan_query(name) for name in ("Deadline", "Event", "Quote")}


class CalendarAndQuoteTestCase(ChangeBatchTestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        super().setUpTestData()
        cls.deadline_manager = user_with_perms("manage_deadlines")
        cls.event_manager = user_with_perms("manage_events")
        cls.quote_manager = user_with_perms("manage_quotes")

    @typing.override
    def setUp(self):
        super().setUp()
        self.deadline = self.new_deadline(name="Release", contract=self.contract)
        self.event = EventFactory.create(
            start_date=datetime.date(2026, 12, 24),
            end_date=datetime.date(2026, 12, 25),
            google_calendar_event_id="google-event",
            google_calendar_sync_status=Success,
            **self.ur_kwargs,
        )
        self.quote = QuoteFactory.create(**self.ur_kwargs)

    def new_deadline(self, **kwargs) -> Deadline:
        values = dict(
            project=self.project,
            start_date=datetime.date(2026, 12, 1),
            end_date=datetime.date(2026, 12, 31),
            google_calendar_event_id="google-deadline",
            google_calendar_sync_status=Success,
            **self.ur_kwargs,
        )
        return Deadline.objects.create(**{**values, **kwargs})

    def plan_kind(self, kind: str, items: list[dict], **kwargs) -> dict:
        return self.run_mutation(PLAN[kind], f"plan{kind}Batch", self.plan_data(items, **kwargs))

    def apply_ok(self, batch: ChangeBatch) -> dict:
        response = self.apply(batch.pk)
        assert response["ok"] is True, response
        return response

    def applied_item(self, kind: str, items: list[dict], index: int = 0) -> ChangeBatchItem:
        batch = self.planned(self.plan_kind(kind, items))
        with self.captureOnCommitCallbacks(execute=False):
            self.apply_ok(batch)
        return batch.items.get(index=index)

    @staticmethod
    def restore(item: ChangeBatchItem) -> dict:
        return {"restore": {"itemId": str(item.pk)}}


class TestDeadlineBatch(CalendarAndQuoteTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.deadline_manager)

    def create_item(self, **kwargs) -> dict:
        return {
            "create": {
                "name": "Beta",
                "project": self.gID(self.project.pk),
                "startDate": "2027-01-04",
                "endDate": "2027-01-29",
                "clientId": new_client_id(),
                **kwargs,
            },
        }

    def test_plan_and_apply(self):
        create_item = self.create_item(contract=self.gID(self.contract.pk), isExternal=False, description="Beta")
        response = self.plan_kind(
            "Deadline",
            [
                create_item,
                {"update": {"id": self.gID(self.deadline.pk), "name": "Release 2", "endDate": "2027-01-15"}},
            ],
        )
        assert response["ok"] is True, response
        before = deadline_handler.snapshot(self.deadline)
        assert response["result"]["items"][0]["after"] == {
            "name": "Beta",
            "description": "Beta",
            "project": str(self.project.pk),
            "contract": str(self.contract.pk),
            "isExternal": False,
            "startDate": "2027-01-04",
            "endDate": "2027-01-29",
            "isArchived": False,
            "clientId": create_item["create"]["clientId"],
        }
        assert response["result"]["items"][1]["before"] == before
        assert response["result"]["items"][1]["after"] == {**before, "name": "Release 2", "endDate": "2027-01-15"}

        batch = self.planned(response)
        with self.captureOnCommitCallbacks(execute=False):
            self.apply_ok(batch)
        created = Deadline.objects.get(client_id=create_item["create"]["clientId"])
        self.deadline.refresh_from_db()
        assert (created.created_by, created.modified_by) == (self.deadline_manager, self.deadline_manager)
        assert (self.deadline.name, self.deadline.end_date) == ("Release 2", datetime.date(2027, 1, 15))
        # Saved rows wait for the worker to sync them
        assert (created.google_calendar_sync_status, self.deadline.google_calendar_sync_status) == (Pending, Pending)
        assert self.deadline.google_calendar_event_id == "google-deadline"

    def test_validation(self):
        other_project_contract = ContractFactory.create(project=self.project_2, **self.ur_kwargs)
        response = self.plan_kind(
            "Deadline",
            [
                self.create_item(startDate="2027-02-01", endDate="2027-01-01"),
                self.create_item(contract=self.gID(other_project_contract.pk)),
                self.create_item(project=self.gID(self.archived_project.pk)),
                self.create_item(contract=self.gID(self.archived_contract.pk)),
                {"update": {"id": self.gID(self.deadline.pk), "project": self.gID(self.project_2.pk)}},
                self.create_item(clientId=self.deadline.client_id),
            ],
        )
        assert self.errors(response) == [
            (0, "nonFieldErrors", ["Start date can't be greater then End date"]),
            (1, "contract", ["The contract belongs to another project."]),
            (2, "project", ["The project is archived."]),
            (3, "contract", ["The contract is archived."]),
            (4, "contract", ["The contract belongs to another project."]),
            (5, "clientId", ["A deadline with this client id already exists."]),
        ]

        # A deadline already in an archived contract can still change
        in_archived_contract = self.new_deadline(contract=self.archived_contract, is_archived=True)
        response = self.plan_kind("Deadline", [{"update": {"id": self.gID(in_archived_contract.pk), "name": "X"}}])
        assert response["ok"] is True, response
        response = self.plan_kind("Deadline", [{"unarchive": self.target(in_archived_contract)}])
        assert self.errors(response) == [
            (0, "nonFieldErrors", ["The deadline's contract is archived. Unarchive the contract first."]),
        ]

    def test_archive(self):
        batch = self.planned(self.plan_kind("Deadline", [{"archive": self.target(self.deadline)}]))
        with self.captureOnCommitCallbacks(execute=False):
            self.apply_ok(batch)
        self.deadline.refresh_from_db()
        assert self.deadline.is_archived is True

    def test_apply_locks_the_projects_and_contracts(self):
        batch = self.planned(
            self.plan_kind(
                "Deadline",
                [{"update": {"id": self.gID(self.deadline.pk), "contract": self.gID(self.contract_2.pk)}}],
            ),
        )
        with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=False):
            self.apply_ok(batch)
        contract_ids = ", ".join(str(pk) for pk in sorted((self.contract.pk, self.contract_2.pk)))
        assert (
            f'SELECT "track_contract"."id" FROM "track_contract" WHERE "track_contract"."id" IN ({contract_ids})'
            ' ORDER BY "track_contract"."id" ASC FOR NO KEY UPDATE'
        ) in [query["sql"] for query in queries.captured_queries]

    def test_delete_and_restore(self):
        delete_item = self.applied_item("Deadline", [{"delete": self.target(self.deadline)}])
        assert not Deadline.objects.filter(pk=self.deadline.pk).exists()
        assert delete_item.before == {
            **deadline_handler.snapshot(self.deadline),
            "createdBy": str(self.owner.pk),
            "createdAt": self.deadline.created_at.isoformat(),
            "googleCalendarEventId": "google-deadline",
        }

        Project.objects.filter(pk=self.project.pk).update(is_archived=True)
        assert self.errors(self.plan_kind("Deadline", [self.restore(delete_item)])) == [
            (0, "project", ["The project is archived."]),
        ]
        Project.objects.filter(pk=self.project.pk).update(is_archived=False)
        Contract.objects.filter(pk=self.contract.pk).update(is_archived=True)
        assert self.errors(self.plan_kind("Deadline", [self.restore(delete_item)])) == [
            (0, "contract", ["The contract is archived."]),
        ]
        Contract.objects.filter(pk=self.contract.pk).update(is_archived=False)

        self.applied_item("Deadline", [self.restore(delete_item)])
        restored = Deadline.objects.get(pk=self.deadline.pk)
        assert deadline_handler.snapshot(restored) == deadline_handler.snapshot(self.deadline)
        assert (restored.client_id, restored.created_by, restored.created_at) == (
            self.deadline.client_id,
            self.owner,
            self.deadline.created_at,
        )
        # The sync creates a new Google Calendar event
        assert (restored.google_calendar_event_id, restored.google_calendar_sync_status) == (None, Pending)

        assert self.errors(self.plan_kind("Deadline", [self.restore(delete_item)])) == [
            (0, "itemId", ["The delete item is already restored."]),
        ]
        second_delete = self.applied_item("Deadline", [{"delete": self.target(restored)}])
        Deadline.objects.create(
            pk=self.deadline.pk,
            name="Taken",
            project=self.project,
            start_date=datetime.date(2026, 12, 1),
            end_date=datetime.date(2026, 12, 2),
            **self.ur_kwargs,
        )
        assert self.errors(self.plan_kind("Deadline", [self.restore(second_delete)])) == [
            (0, "itemId", ["The deadline exists. Only a deleted deadline can be restored."]),
        ]


class FakeGoogleRequest:
    def __init__(self, run: typing.Callable[[], dict | None]):
        self.run = run

    def execute(self):
        return self.run()


class FakeGoogleCalendarEvents:
    """
    The events of one Google calendar: an id stays taken once used, also by a deleted event, and an insert with a
    taken id fails with 409
    """

    def __init__(self):
        self.stored: dict[str, dict] = {}
        # Ids that are taken, but whose event Google no longer serves
        self.purged_ids: set[str] = set()
        self.random_ids = itertools.count(1)
        self.lose_next_answer = False
        self.on_insert: typing.Callable[[dict], object] | None = None
        # Runs before Google applies an update, e.g. while the update is on its way
        self.on_update: typing.Callable[[str], object] | None = None
        self.delete_errors: list[Exception] = []

    def live(self) -> dict[str, dict]:
        return {event_id: event for event_id, event in self.stored.items() if event["status"] == "confirmed"}

    def insert(self, *, calendarId: str, body: dict) -> FakeGoogleRequest:  # noqa: N803
        return FakeGoogleRequest(lambda: self._insert(body))

    def _insert(self, body: dict) -> dict:
        event_id = body.get("id") or f"random{next(self.random_ids)}"
        if event_id in self.stored or event_id in self.purged_ids:
            raise google_error(409)
        self.stored[event_id] = {**body, "id": event_id, "status": "confirmed", "htmlLink": f"link-{event_id}"}
        if self.on_insert:
            self.on_insert(body)
        if self.lose_next_answer:
            self.lose_next_answer = False
            raise httplib2.HttpLib2Error("Connection closed after the insert")
        return dict(self.stored[event_id])

    def _stored(self, event_id: str) -> dict:
        if event_id not in self.stored:
            raise google_error(404)
        return self.stored[event_id]

    def get(self, *, calendarId: str, eventId: str) -> FakeGoogleRequest:  # noqa: N803
        return FakeGoogleRequest(lambda: dict(self._stored(eventId)))

    def update(self, *, calendarId: str, eventId: str, body: dict) -> FakeGoogleRequest:  # noqa: N803
        def run() -> dict:
            if self.on_update:
                self.on_update(eventId)
            stored = self._stored(eventId)
            self.stored[eventId] = {**body, "id": eventId, "status": body.get("status", stored["status"])}
            self.stored[eventId]["htmlLink"] = f"link-{eventId}"
            return dict(self.stored[eventId])

        return FakeGoogleRequest(run)

    def delete(self, *, calendarId: str, eventId: str) -> FakeGoogleRequest:  # noqa: N803
        def run() -> None:
            if self.delete_errors:
                raise self.delete_errors.pop(0)
            stored = self._stored(eventId)
            if stored["status"] == "cancelled":
                raise google_error(410)
            stored["status"] = "cancelled"

        return FakeGoogleRequest(run)


def google_error(status: int) -> GoogleHttpError:
    return GoogleHttpError(httplib2.Response({"status": status}), b"")


class QueuedTasks:
    """
    The Celery tasks queued while `record` replaces `Task.apply_async`: (task name, args, kwargs, countdown)
    """

    def __init__(self):
        self.queued: list[tuple[str, tuple, dict, int | None]] = []
        self.ran: list[tuple[str, tuple, dict, int | None]] = []

    def record(self, task, args=None, kwargs=None, *_, countdown=None, **_options):
        self.queued.append((task.name, tuple(args or ()), dict(kwargs or {}), countdown))

    def run_all(self, limit: int = 20, *, deletes_last: bool = False):
        """
        Run the queued tasks in order, with the tasks that they queue. `deletes_last` runs the delete tasks after the
        others, like a delete retried after a backoff
        """
        for _ in range(limit):
            if not self.queued:
                return
            index = 0
            if deletes_last:
                index = next((i for i, task in enumerate(self.queued) if "delete" not in task[0]), 0)
            task = self.queued.pop(index)
            self.ran.append(task)
            name, args, kwargs, _countdown = task
            celery_app.tasks[name](*args, **kwargs)
        raise AssertionError(f"Still queued after {limit} tasks: {self.queued}")


@contextlib.contextmanager
def queued_tasks() -> typing.Iterator[QueuedTasks]:
    tasks = QueuedTasks()
    with mock.patch.object(CeleryTask, "apply_async", autospec=True, side_effect=tasks.record):
        yield tasks


class StuckError(BaseException):
    """
    Stops a test that waits too long. A `BaseException`, so the code under test doesn't catch it
    """


SYNC_TASK = "apps.common.tasks.sync_change_batch_with_google_calendar"
DELETE_TASK = "apps.common.tasks.delete_google_calendar_events"


def sync_retry(*pks: int, attempt: int = 2) -> tuple:
    return (SYNC_TASK, ("project.Deadline", list(pks)), {"attempt": attempt}, common_tasks.CHANGE_BATCH_SYNC_RETRY_DELAY)


class TestGoogleCalendarSync(CalendarAndQuoteTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.superuser)

    def test_apply_calls_google_after_commit(self):
        other = self.new_deadline(name="Old", google_calendar_event_id="google-old")
        create_item = {
            "create": {
                "name": "Beta",
                "project": self.gID(self.project.pk),
                "startDate": "2027-01-04",
                "endDate": "2027-01-29",
                "clientId": new_client_id(),
            },
        }
        batch = self.planned(
            self.plan_kind(
                "Deadline",
                [
                    create_item,
                    {"update": {"id": self.gID(self.deadline.pk), "name": "Release 2"}},
                    {"delete": self.target(other)},
                ],
            ),
        )
        with (
            mock.patch.object(common_tasks, "GoogleCalendar") as google_calendar,
            mock.patch.object(Deadline, "delete", side_effect=AssertionError("Deadline.delete calls Google")),
            queued_tasks() as tasks,
        ):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                self.apply_ok(batch)
            # Nothing reaches Google, or the queue, inside the transaction
            assert google_calendar.call_count == 0
            assert tasks.queued == []
            # The sync and the deletes are queued by commit callbacks of their own
            assert len(callbacks) == 2
            for callback in callbacks:
                callback()
        created = Deadline.objects.get(client_id=create_item["create"]["clientId"])
        assert tasks.queued == [
            (SYNC_TASK, ("project.Deadline", sorted((created.pk, self.deadline.pk))), {}, None),
            self.batch_delete(batch.pk, ("DEADLINE", other.pk, "google-old")),
        ]

    @staticmethod
    def batch_delete(batch_id: int | None, *events: tuple[str, int, str], attempt: int = 1) -> tuple:
        """
        The delete task queued for `events`: (kind, target id, Google Calendar event id)
        """
        return (
            DELETE_TASK,
            (),
            {
                "batch_id": batch_id,
                "events": [
                    {"kind": kind, "target_id": target_id, "google_calendar_event_id": event_id}
                    for kind, target_id, event_id in events
                ],
                "attempt": attempt,
            },
            None,
        )

    @staticmethod
    def google_event(event_id: str) -> dict:
        return {"id": event_id, "htmlLink": f"https://calendar.google.com/event?eid={event_id}"}

    @contextlib.contextmanager
    def sync(self, **calendar_methods) -> typing.Iterator[tuple[mock.MagicMock, QueuedTasks]]:
        """
        Mock Google Calendar, with its methods set from `calendar_methods`, and record the queued tasks
        """
        with mock.patch.object(common_tasks, "GoogleCalendar") as google_calendar, queued_tasks() as tasks:
            calendar = google_calendar.return_value
            calendar.configure_mock(**calendar_methods)
            yield calendar, tasks

    @staticmethod
    def sync_status(deadline: Deadline) -> tuple:
        deadline.refresh_from_db()
        return (deadline.google_calendar_sync_status, deadline.google_calendar_event_id)

    def test_task_syncs(self):
        Deadline.objects.filter(pk=self.deadline.pk).update(google_calendar_sync_status=Pending)
        new = self.new_deadline(name="New", google_calendar_event_id=None, google_calendar_sync_status=Pending)
        synced = self.new_deadline(name="Synced", google_calendar_event_id="google-synced")
        with self.sync(
            **{
                "update_remote_event.return_value": self.google_event("google-deadline"),
                "insert_remote_event.return_value": self.google_event("google-new"),
            },
        ) as (calendar, tasks):
            common_tasks.sync_change_batch_with_google_calendar(
                "project.Deadline",
                [self.deadline.pk, new.pk, synced.pk],
            )
        assert [call.args[0].pk for call in calendar.update_remote_event.call_args_list] == [self.deadline.pk]
        assert [call.args[0].pk for call in calendar.insert_remote_event.call_args_list] == [new.pk]
        assert calendar.delete_event_by_id.call_count == 0
        assert tasks.queued == []
        assert self.sync_status(self.deadline) == (Success, "google-deadline")
        assert self.sync_status(new) == (Success, "google-new")
        assert new.google_calendar_html_link == "https://calendar.google.com/event?eid=google-new"

    def test_sync_creates_an_event_that_is_gone(self):
        Deadline.objects.filter(pk=self.deadline.pk).update(google_calendar_sync_status=Pending)
        with self.sync(
            **{"update_remote_event.return_value": None, "insert_remote_event.return_value": self.google_event("new")},
        ):
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [self.deadline.pk])
        assert self.sync_status(self.deadline) == (Success, "new")

    def test_later_sync_updates_the_event_an_earlier_one_created(self):
        # Two batches queued a sync of a deadline without a Google event
        deadline = self.new_deadline(name="New", google_calendar_event_id=None, google_calendar_sync_status=Pending)
        with self.sync(
            **{
                "insert_remote_event.return_value": self.google_event("google-new"),
                "update_remote_event.return_value": self.google_event("google-new"),
            },
        ) as (calendar, _):
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
            # The second task finds the deadline synced
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
            assert (calendar.insert_remote_event.call_count, calendar.update_remote_event.call_count) == (1, 0)
            # A later edit makes it pending again, and the next task updates the event
            Deadline.objects.filter(pk=deadline.pk).update(name="Renamed", google_calendar_sync_status=Pending)
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
            assert (calendar.insert_remote_event.call_count, calendar.update_remote_event.call_count) == (1, 1)
        assert self.sync_status(deadline) == (Success, "google-new")

    def test_row_changed_during_the_sync_stays_pending(self):
        deadline = self.new_deadline(name="New", google_calendar_event_id=None, google_calendar_sync_status=Pending)

        def insert_while_a_batch_commits(timur_obj):
            Deadline.objects.filter(pk=deadline.pk).update(
                name="Newer",
                modified_at=timur_obj.modified_at + datetime.timedelta(seconds=1),
            )
            return self.google_event("google-new")

        with self.sync(**{"insert_remote_event.side_effect": insert_while_a_batch_commits}) as (calendar, tasks):
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
        # The event id is stored, so the next sync updates the event instead of creating another
        assert self.sync_status(deadline) == (Pending, "google-new")
        assert deadline.name == "Newer"
        assert tasks.queued == [sync_retry(deadline.pk)]

    @contextlib.contextmanager
    def sync_locked_by_another_worker(self, deadline: Deadline) -> typing.Iterator[None]:
        other = connections.create_connection(DEFAULT_DB_ALIAS)
        try:
            with other.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_lock(%s)",
                    [common_tasks.google_calendar_sync_lock_key(Deadline, deadline.pk)],
                )
            yield
        finally:
            other.close()

    def test_row_another_worker_syncs_is_synced_again(self):
        deadline = self.new_deadline(name="New", google_calendar_event_id=None, google_calendar_sync_status=Pending)
        with self.sync_locked_by_another_worker(deadline), self.sync() as (calendar, tasks):
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk, self.deadline.pk])
            assert calendar.insert_remote_event.call_count == 0
            assert tasks.queued == [sync_retry(deadline.pk)]
            # The last attempt gives up, and the row stays pending for `sync-timur-data`
            tasks.queued.clear()
            with self.assertLogs(common_tasks.logger, level="WARNING") as logs:
                common_tasks.sync_change_batch_with_google_calendar(
                    "project.Deadline",
                    [deadline.pk],
                    attempt=common_tasks.CHANGE_BATCH_SYNC_MAX_ATTEMPTS,
                )
            assert tasks.queued == []
            assert "Gave up syncing project.Deadline" in logs.records[-1].getMessage()
        assert self.sync_status(deadline) == (Pending, None)
        # The lock is released once the task ends
        with self.sync(**{"insert_remote_event.return_value": self.google_event("google-new")}):
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
        assert self.sync_status(deadline) == (Success, "google-new")

    def test_event_created_for_a_row_deleted_during_the_sync_is_deleted(self):
        deadline = self.new_deadline(name="New", google_calendar_event_id=None, google_calendar_sync_status=Pending)

        def insert_while_a_batch_deletes(_timur_obj):
            Deadline.objects.filter(pk=deadline.pk).delete()
            return self.google_event("google-new")

        with self.sync(**{"insert_remote_event.side_effect": insert_while_a_batch_deletes}) as (calendar, tasks):
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
            # The retrying delete task deletes the event, and the row's own event id an insert may have used
            assert calendar.delete_event_by_id.call_count == 0
            assert tasks.queued == [
                self.batch_delete(
                    None,
                    ("DEADLINE", deadline.pk, "google-new"),
                    ("DEADLINE", deadline.pk, row_event_id(Deadline, deadline.pk)),
                ),
            ]
            tasks.run_all()
        assert calendar.delete_event_by_id.call_args_list == [
            mock.call("google-new"),
            mock.call(row_event_id(Deadline, deadline.pk)),
        ]

    def test_update_remote_event(self):
        with mock.patch.object(GoogleCalendar, "__init__", return_value=None):
            gc = GoogleCalendar()
        gc.calendar_id = "calendar"
        gc.service = mock.MagicMock()
        events = gc.service.events.return_value
        get, update = events.get.return_value.execute, events.update.return_value.execute
        for status in (404, 410):
            get.side_effect = self.google_error(status)
            assert gc.update_remote_event(self.deadline) is None
        get.side_effect = None
        get.return_value = {"id": "google-deadline", "status": "confirmed"}
        update.return_value = {"id": "google-deadline", "status": "cancelled"}
        assert gc.update_remote_event(self.deadline) is None
        update.return_value = {"id": "google-deadline", "status": "confirmed"}
        assert gc.update_remote_event(self.deadline) == {"id": "google-deadline", "status": "confirmed"}
        assert events.update.call_args.kwargs["body"]["summary"].endswith(self.deadline.display_name)
        update.side_effect = self.google_error(500)
        with pytest.raises(GoogleHttpError):
            gc.update_remote_event(self.deadline)

    def test_failed_sync(self):
        Deadline.objects.filter(pk=self.deadline.pk).update(google_calendar_sync_status=Pending)
        with mock.patch.object(common_tasks, "GoogleCalendar", side_effect=Exception("No calendar configured")):
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [self.deadline.pk])
        assert self.sync_status(self.deadline) == (Pending, "google-deadline")

        with self.sync(**{"update_remote_event.side_effect": httplib2.HttpLib2Error("timed out")}):
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [self.deadline.pk])
        assert self.sync_status(self.deadline) == (Pending, "google-deadline")

        with self.sync(**{"update_remote_event.side_effect": self.google_error(400)}) as (_, tasks):
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [self.deadline.pk])
        assert self.sync_status(self.deadline) == (Failure, "google-deadline")
        assert tasks.queued == []

    DELETE_GONE = ("DEADLINE", 3, "gone")

    def delete_event(
        self,
        side_effect: typing.Any,
        events: tuple[tuple[str, int, str], ...] = (DELETE_GONE,),
    ) -> tuple[mock.MagicMock, QueuedTasks]:
        """
        Run the delete task, and the tasks that retry it, with Google's delete returning or raising `side_effect`
        """
        with mock.patch.object(common_tasks, "GoogleCalendar") as google_calendar, queued_tasks() as tasks:
            google_calendar.return_value.delete_event_by_id.side_effect = side_effect
            name, args, kwargs, _ = self.batch_delete(7, *events)
            celery_app.tasks[name](*args, **kwargs)
            tasks.run_all()
        return google_calendar.return_value.delete_event_by_id, tasks

    @staticmethod
    def google_error(status: int) -> GoogleHttpError:
        return GoogleHttpError(httplib2.Response({"status": status}), b"")

    def test_failed_delete_retries(self):
        delete, tasks = self.delete_event([self.google_error(503), TimeoutError("timed out"), None])
        assert delete.call_args_list == [mock.call("gone")] * 3
        # Exponential backoff
        assert [countdown for *_, countdown in tasks.ran] == [30, 60]

    def test_failed_token_refresh_retries_the_delete(self):
        delete, tasks = self.delete_event([GoogleRefreshError("The token endpoint is down"), None])
        assert delete.call_args_list == [mock.call("gone")] * 2
        assert len(tasks.ran) == 1

    def test_failed_delete_retries_only_that_event(self):
        failures = iter([self.google_error(503)])

        def delete(event_id: str):
            if event_id == "first":
                failure = next(failures, None)
                if failure:
                    raise failure

        delete_event_by_id, tasks = self.delete_event(
            delete,
            (("DEADLINE", 3, "first"), ("DEADLINE", 4, "second")),
        )
        # The retry deletes the failed event only
        assert delete_event_by_id.call_args_list == [mock.call("first"), mock.call("second"), mock.call("first")]
        assert tasks.ran == [self.batch_delete(7, ("DEADLINE", 3, "first"), attempt=2)[:3] + (30,)]

    def test_gone_event_counts_as_deleted(self):
        for status in (404, 410):
            with self.assertNoLogs(common_tasks.logger, level="ERROR"):
                delete, tasks = self.delete_event([self.google_error(status)])
            assert delete.call_count == 1
            assert tasks.ran == []

    def test_delete_gives_up_after_retries(self):
        with self.assertLogs(common_tasks.logger, level="ERROR") as logs:
            delete, _ = self.delete_event([self.google_error(500)] * 6)
        # The first try and 5 retries
        assert delete.call_count == 6
        assert [record.getMessage() for record in logs.records] == [
            "Failed to delete google calendar event gone of DEADLINE 3 deleted by change batch 7",
        ]

    def test_delete_uses_the_event_id_at_apply(self):
        deadline = self.new_deadline(name="Unsynced", google_calendar_event_id=None, google_calendar_sync_status=Pending)
        batch = self.planned(self.plan_kind("Deadline", [{"delete": self.target(deadline)}]))
        # The worker syncs the deadline between plan and apply
        Deadline.objects.filter(pk=deadline.pk).update(
            google_calendar_event_id="synced",
            google_calendar_sync_status=Success,
        )
        with queued_tasks() as tasks, self.captureOnCommitCallbacks(execute=True):
            self.apply_ok(batch)
        assert tasks.queued == [self.batch_delete(batch.pk, ("DEADLINE", deadline.pk, "synced"))]
        assert batch.items.get().before["googleCalendarEventId"] == "synced"

    def test_event_batches_reload_the_cache_after_commit(self):
        batch = self.planned(
            self.plan_kind("Event", [{"update": {"id": self.gID(self.event.pk), "name": "Winter break"}}]),
        )
        with mock.patch.object(Event, "reload_cache") as reload_cache, queued_tasks() as tasks:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                self.apply_ok(batch)
            assert reload_cache.call_count == 0
            for callback in callbacks:
                callback()
            assert reload_cache.call_count == 1
        assert tasks.queued == [(SYNC_TASK, ("common.Event", [self.event.pk]), {}, None)]

    def test_failed_commit_callback_skips_no_other(self):
        deleted = [
            EventFactory.create(
                start_date=datetime.date(2027, 1, day),
                end_date=datetime.date(2027, 1, day),
                google_calendar_event_id=f"google-{day}",
                google_calendar_sync_status=Success,
                **self.ur_kwargs,
            )
            for day in (1, 2)
        ]
        batch = self.planned(
            self.plan_kind(
                "Event",
                [
                    {"update": {"id": self.gID(self.event.pk), "name": "Winter break"}},
                    *({"delete": self.target(event)} for event in deleted),
                ],
            ),
        )
        reload_cache = mock.Mock(side_effect=ConnectionError("The cache is down"), __qualname__="Event.reload_cache")
        with (
            mock.patch.object(Event, "reload_cache", reload_cache),
            mock.patch.object(
                CeleryTask,
                "apply_async",
                autospec=True,
                side_effect=ConnectionError("The broker is down"),
            ) as apply_async,
            self.assertLogs(google_calendar_batches.logger, level="ERROR") as sync_logs,
            self.assertLogs(common_tasks.logger, level="ERROR") as delete_logs,
            self.captureOnCommitCallbacks(execute=True) as callbacks,
        ):
            self.apply_ok(batch)
        assert len(callbacks) == 3
        assert reload_cache.call_count == 1
        assert apply_async.call_count == 2
        assert [record.getMessage() for record in sync_logs.records] == [
            f"Failed to queue the google calendar sync of common.Event [{self.event.pk}]",
        ]
        # Every lost delete is logged with its ids
        assert [record.getMessage() for record in delete_logs.records] == [
            f"Failed to queue the delete of google calendar event google-{day} of EVENT {event.pk}"
            f" deleted by change batch {batch.pk}"
            for day, event in zip((1, 2), deleted, strict=True)
        ]

    def test_failed_apply_enqueues_nothing(self):
        batch = self.planned(self.plan_kind("Event", [{"update": {"id": self.gID(self.event.pk), "name": "Winter"}}]))
        Event.objects.filter(pk=self.event.pk).update(name="Changed")
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            assert self.apply(batch.pk)["ok"] is False
        assert callbacks == []

    @contextlib.contextmanager
    def fake_google(self) -> typing.Iterator[tuple[FakeGoogleCalendarEvents, QueuedTasks]]:
        """
        A real `GoogleCalendar` on a fake calendar, and the queued tasks, recorded
        """
        fake = FakeGoogleCalendarEvents()
        with (
            mock.patch.object(config, "GOOGLE_CALENDAR_ID", "calendar"),
            mock.patch.object(
                GoogleServiceAccount,
                "_load_service_account",
                return_value=types.SimpleNamespace(events=lambda: fake),
            ),
            queued_tasks() as tasks,
        ):
            yield fake, tasks

    def pending_deadline(self, name: str) -> Deadline:
        return self.new_deadline(name=name, google_calendar_event_id=None, google_calendar_sync_status=Pending)

    def admin_save(self, deadline: Deadline):
        request = RequestFactory().post("/")
        request.user = self.superuser
        request._messages = mock.Mock()  # type: ignore[reportAttributeAccessIssue]
        with self.captureOnCommitCallbacks(execute=True):
            admin.site._registry[Deadline].save_model(request, deadline, None, True)

    def test_admin_save_leaves_a_row_another_worker_syncs(self):
        deadline = self.pending_deadline("New")
        with self.fake_google() as (calendar, tasks):
            with self.sync_locked_by_another_worker(deadline):
                self.admin_save(deadline)
            assert calendar.live() == {}
            assert tasks.queued == [sync_retry(deadline.pk)]
            # Once the other worker is done, the admin save syncs the row
            self.admin_save(deadline)
        assert list(calendar.live()) == [row_event_id(Deadline, deadline.pk)]
        assert self.sync_status(deadline) == (Success, row_event_id(Deadline, deadline.pk))

    def test_sync_timur_data_reads_each_row_under_the_lock(self):
        synced = self.pending_deadline("Synced")
        locked = self.pending_deadline("Locked")
        deleted = self.pending_deadline("Deleted")
        with self.fake_google() as (calendar, tasks), self.sync_locked_by_another_worker(locked):
            # A batch deletes a row while the command syncs another
            calendar.on_insert = lambda _body: Deadline.objects.filter(pk=deleted.pk).delete()
            call_command("google_calendar", "sync-timur-data", "--deadlines", stdout=io.StringIO())
        # The locked row is left to the other worker, and the deleted row gets no event
        assert list(calendar.live()) == [row_event_id(Deadline, synced.pk)]
        assert self.sync_status(synced) == (Success, row_event_id(Deadline, synced.pk))
        assert self.sync_status(locked) == (Pending, None)
        assert tasks.queued == [sync_retry(locked.pk)]

    def test_row_changed_during_the_sync_is_synced_again(self):
        deadline = self.pending_deadline("New")

        def insert_while_the_admin_saves(_body):
            # An unlocked writer saves a new name and marks the row synced
            Deadline.objects.filter(pk=deadline.pk).update(
                name="Newer",
                modified_at=deadline.modified_at + datetime.timedelta(seconds=1),
                google_calendar_sync_status=Success,
            )

        with self.fake_google() as (calendar, tasks):
            calendar.on_insert = insert_while_the_admin_saves
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
            calendar.on_insert = None
            assert self.sync_status(deadline) == (Pending, row_event_id(Deadline, deadline.pk))
            assert tasks.queued == [sync_retry(deadline.pk)]
            # The queued task syncs the new name, and queues no other
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk], attempt=2)
            assert len(tasks.queued) == 1
        assert self.sync_status(deadline) == (Success, row_event_id(Deadline, deadline.pk))
        [event] = calendar.live().values()
        assert event["summary"].endswith("Newer")

    def test_insert_sends_the_row_event_id(self):
        deadline = self.pending_deadline("New")
        event = EventFactory.create(
            start_date=datetime.date(2027, 1, 1),
            end_date=datetime.date(2027, 1, 1),
            google_calendar_sync_status=Pending,
            **self.ur_kwargs,
        )
        with self.fake_google() as (calendar, _):
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
            common_tasks.sync_change_batch_with_google_calendar("common.Event", [event.pk])
        assert sorted(calendar.live()) == sorted([row_event_id(Deadline, deadline.pk), row_event_id(Event, event.pk)])
        for event_id in calendar.live():
            assert re.fullmatch(r"[a-v0-9]{5,1024}", event_id)
        assert self.sync_status(deadline) == (Success, row_event_id(Deadline, deadline.pk))

    def test_row_event_id_is_unique_per_environment(self):
        domain_id = re.fullmatch(r"timur([a-v0-9]{8})deadline42", row_event_id(Deadline, 42))
        assert domain_id is not None
        digest = hashlib.sha256(settings.APP_DOMAIN.geturl().encode()).digest()
        assert domain_id[1] == base64.b32hexencode(digest).decode().lower()[:8]
        # The same for every call in one environment
        assert row_event_id(Deadline, 42) == row_event_id(Deadline, 42)
        assert row_event_id(Event, 42) == f"timur{domain_id[1]}event42"
        with override_settings(APP_DOMAIN=urllib.parse.urlparse("https://other.example.com")):
            other = row_event_id(Deadline, 42)
        assert re.fullmatch(r"timur[a-v0-9]{8}deadline42", other)
        assert other != row_event_id(Deadline, 42)
        for event_id in (row_event_id(Deadline, 42), other, row_event_id(Event, 2**63 - 1)):
            assert re.fullmatch(r"[a-v0-9]{5,1024}", event_id)

    def test_lost_insert_answer_makes_no_second_event(self):
        deadline = self.pending_deadline("New")
        with self.fake_google() as (calendar, _):
            # Google creates the event, but the answer is lost
            calendar.lose_next_answer = True
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
            assert self.sync_status(deadline) == (Pending, None)
            Deadline.objects.filter(pk=deadline.pk).update(name="Renamed")
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
        assert self.sync_status(deadline) == (Success, row_event_id(Deadline, deadline.pk))
        [event] = calendar.live().values()
        assert event["summary"].endswith("Renamed")

    def test_insert_of_a_taken_id_updates_that_event(self):
        deadline = self.pending_deadline("Restored")
        event_id = row_event_id(Deadline, deadline.pk)
        with self.fake_google() as (calendar, _):
            # The event of the row before its delete and restore
            calendar.stored[event_id] = {"id": event_id, "summary": "Deleted", "status": "cancelled"}
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
        assert self.sync_status(deadline) == (Success, event_id)
        assert list(calendar.live()) == [event_id]
        assert calendar.stored[event_id]["summary"].endswith("Restored")

    def test_insert_of_a_taken_id_that_is_gone_gets_an_id_from_google(self):
        deadline = self.pending_deadline("New")
        with self.fake_google() as (calendar, _):
            calendar.purged_ids.add(row_event_id(Deadline, deadline.pk))
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
        assert self.sync_status(deadline) == (Success, "random1")

    def test_delete_leaves_the_event_of_a_restored_row(self):
        delete, _ = self.delete_event(
            None,
            (
                # A row restored with its pk syncs its event back
                ("DEADLINE", self.deadline.pk, row_event_id(Deadline, self.deadline.pk)),
                # The event of an earlier sync, with an id from Google, isn't the restored row's
                ("DEADLINE", self.deadline.pk, "google-deadline"),
            ),
        )
        delete.assert_called_once_with("google-deadline")

    def test_calendar_tasks_are_acknowledged_once_they_end(self):
        for task in (
            common_tasks.sync_change_batch_with_google_calendar,
            common_tasks.delete_google_calendar_events,
        ):
            assert (task.acks_late, task.reject_on_worker_lost, task.ignore_result) == (True, True, True)
        # Celery reads `CELERY_TASK_ACKS_LATE`, and only the calendar tasks are acknowledged late
        assert not hasattr(settings, "CELERY_ACKS_LATE")
        assert celery_app.conf.task_acks_late is False

    def test_apply_queues_one_delete_task_for_the_batch(self):
        deleted = [self.new_deadline(name=f"Old {day}", google_calendar_event_id=f"google-{day}") for day in (1, 2, 3)]
        batch = self.planned(self.plan_kind("Deadline", [{"delete": self.target(deadline)} for deadline in deleted]))
        with queued_tasks() as tasks, self.captureOnCommitCallbacks(execute=True):
            self.apply_ok(batch)
        assert tasks.queued == [
            self.batch_delete(
                batch.pk,
                *(("DEADLINE", deadline.pk, f"google-{day}") for day, deadline in enumerate(deleted, 1)),
            ),
        ]

    @contextlib.contextmanager
    def hanging_broker(self) -> typing.Iterator[None]:
        """
        Point Celery at a broker that accepts connections and never answers, and stop the test after 30 seconds
        """
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(50)
        accepted: list[socket.socket] = []

        def accept():
            with contextlib.suppress(OSError):
                while True:
                    accepted.append(listener.accept()[0])

        threading.Thread(target=accept, daemon=True).start()
        url = f"redis://127.0.0.1:{listener.getsockname()[1]}/0"

        def stuck(*_):
            raise StuckError

        previous_handler = signal.signal(signal.SIGALRM, stuck)
        signal.alarm(30)
        try:
            with (
                override_settings(CELERY_TASK_ALWAYS_EAGER=False, CELERY_BROKER_URL=url, CELERY_BROKER_WRITE_URL=url),
                # Connection pools made for the hanging broker, dropped afterwards
                mock.patch.object(celery_app, "_pool", None),
                mock.patch.object(celery_app.amqp, "_producer_pool", None),
            ):
                try:
                    yield
                finally:
                    if (pool := vars(celery_app).get("_pool")) is not None:
                        pool.force_close_all()
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous_handler)
            listener.close()
            for connection_ in accepted:
                connection_.close()

    def test_apply_doesnt_wait_for_a_hanging_broker(self):
        deleted = [self.new_deadline(name=f"Old {day}", google_calendar_event_id=f"google-{day}") for day in range(5)]
        batch = self.planned(
            self.plan_kind(
                "Deadline",
                [
                    {"update": {"id": self.gID(self.deadline.pk), "name": "Release 2"}},
                    *({"delete": self.target(deadline)} for deadline in deleted),
                ],
            ),
        )
        with (
            self.hanging_broker(),
            self.assertLogs(google_calendar_batches.logger, level="ERROR") as sync_logs,
            self.assertLogs(common_tasks.logger, level="ERROR") as delete_logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            started = time.monotonic()
            self.apply_ok(batch)
        # One attempt for the sync, and one for the deletes
        assert time.monotonic() - started < 4 * common_tasks.GOOGLE_CALENDAR_PUBLISH_TIMEOUT
        assert [record.getMessage() for record in sync_logs.records] == [
            f"Failed to queue the google calendar sync of project.Deadline [{self.deadline.pk}]",
        ]
        assert [record.getMessage() for record in delete_logs.records] == [
            *(
                f"Failed to queue the delete of google calendar event google-{day} of DEADLINE {deadline.pk}"
                f" deleted by change batch {batch.pk}"
                for day, deadline in enumerate(deleted)
            ),
        ]

    def deleted_by_a_batch(self, deadline: Deadline) -> ChangeBatchItem:
        batch = self.planned(self.plan_kind("Deadline", [{"delete": self.target(deadline)}]))
        with self.captureOnCommitCallbacks(execute=True):
            self.apply_ok(batch)
        return batch.items.get()

    def restored_by_a_batch(self, delete_item: ChangeBatchItem):
        batch = self.planned(self.plan_kind("Deadline", [self.restore(delete_item)]))
        with self.captureOnCommitCallbacks(execute=True):
            self.apply_ok(batch)

    def test_event_of_a_row_deleted_during_the_insert_is_deleted_after_a_failure(self):
        deadline = self.pending_deadline("New")
        with self.fake_google() as (calendar, tasks):
            calendar.on_insert = lambda _body: Deadline.objects.filter(pk=deadline.pk).delete()
            calendar.delete_errors = [google_error(503)]
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
            tasks.run_all()
        assert calendar.live() == {}

    def test_row_deleted_and_restored_during_an_update_ends_with_one_event(self):
        for name, read_event_id in (("Legacy", "google-legacy"), ("Own id", None)):
            with self.subTest(name), self.fake_google() as (calendar, tasks):
                deadline = self.new_deadline(name=name, google_calendar_sync_status=Pending)
                read_event_id = read_event_id or row_event_id(Deadline, deadline.pk)
                Deadline.objects.filter(pk=deadline.pk).update(google_calendar_event_id=read_event_id)
                deadline.refresh_from_db()
                calendar.stored[read_event_id] = {"id": read_event_id, "summary": name, "status": "confirmed"}

                def delete_and_restore(_event_id, deadline=deadline):
                    calendar.on_update = None
                    self.restored_by_a_batch(self.deleted_by_a_batch(deadline))

                calendar.on_update = delete_and_restore
                common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
                # The delete task's first try fails, and its retry comes after the syncs
                tasks.run_all(deletes_last=True)
                status, event_id = self.sync_status(deadline)
                assert list(calendar.live()) == [event_id]
                assert status == Success

    def test_late_update_of_a_deleted_row_leaves_no_event(self):
        deadline = self.pending_deadline("New")
        event_id = row_event_id(Deadline, deadline.pk)
        Deadline.objects.filter(pk=deadline.pk).update(google_calendar_event_id=event_id)
        deadline.refresh_from_db()
        with self.fake_google() as (calendar, tasks):
            calendar.stored[event_id] = {"id": event_id, "summary": "New", "status": "confirmed"}

            def delete_while_the_update_is_on_its_way(_event_id):
                calendar.on_update = None
                self.deleted_by_a_batch(deadline)
                # The batch's delete runs before the update reaches Google, which confirms the event again
                tasks.run_all()
                assert calendar.live() == {}

            calendar.on_update = delete_while_the_update_is_on_its_way
            common_tasks.sync_change_batch_with_google_calendar("project.Deadline", [deadline.pk])
            tasks.run_all()
        assert calendar.live() == {}


class TestEventBatch(CalendarAndQuoteTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.event_manager)

    def test_plan_validation(self):
        response = self.plan_kind(
            "Event",
            [
                {
                    "create": {
                        "name": "Retreat",
                        "type": "RETREAT",
                        "startDate": "2027-03-02",
                        "endDate": "2027-03-01",
                        "clientId": new_client_id(),
                    },
                },
                {"update": {"id": self.gID(self.event.pk), "type": "MISC"}},
            ],
        )
        assert self.errors(response) == [(0, "nonFieldErrors", ["Start date can't be greater then End date"])]

    def test_create_update_delete_and_restore(self):
        client_id = new_client_id()
        create = {"name": "Retreat", "type": "RETREAT", "startDate": "2027-03-01", "endDate": "2027-03-02"}
        response = self.plan_kind(
            "Event",
            [
                {"create": {**create, "clientId": client_id}},
                {"update": {"id": self.gID(self.event.pk), "type": "MISC", "description": "Office closed"}},
            ],
        )
        assert response["ok"] is True, response
        assert response["result"]["items"][0]["after"] == {**create, "description": "", "clientId": client_id}
        assert response["result"]["items"][1]["after"]["type"] == "MISC"
        with self.captureOnCommitCallbacks(execute=False):
            self.apply_ok(self.planned(response))
        created = Event.objects.get(client_id=client_id)
        assert (created.type, created.google_calendar_sync_status) == (Event.Type.RETREAT, Pending)
        self.event.refresh_from_db()
        assert (self.event.type, self.event.description) == (Event.Type.MISC, "Office closed")

        delete_item = self.applied_item("Event", [{"delete": self.target(self.event)}])
        assert not Event.objects.filter(pk=self.event.pk).exists()
        assert delete_item.before["googleCalendarEventId"] == "google-event"
        self.applied_item("Event", [self.restore(delete_item)])
        restored = Event.objects.get(pk=self.event.pk)
        assert event_handler.snapshot(restored) == event_handler.snapshot(self.event)
        assert (restored.client_id, restored.created_by, restored.created_at) == (
            self.event.client_id,
            self.owner,
            self.event.created_at,
        )
        assert (restored.google_calendar_event_id, restored.google_calendar_sync_status) == (None, Pending)
        assert self.errors(self.plan_kind("Event", [self.restore(delete_item)])) == [
            (0, "itemId", ["The delete item is already restored."]),
        ]


class TestQuoteBatch(CalendarAndQuoteTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.quote_manager)

    def test_delete_blocked_while_a_standup_uses_the_quote(self):
        DailyUserStandupFactory.create(date=datetime.date(2026, 12, 1), quote=self.quote)
        free = QuoteFactory.create(**self.ur_kwargs)
        response = self.plan_kind("Quote", [{"delete": self.target(self.quote)}, {"delete": self.target(free)}])
        assert self.errors(response) == [
            (0, "id", ["The quote can't be deleted while other records reference it: 1 daily user standup."]),
        ]
        self.applied_item("Quote", [{"delete": self.target(free)}])
        assert not Quote.objects.filter(pk=free.pk).exists()

    def test_create_update_delete_and_restore(self):
        client_id = new_client_id()
        response = self.plan_kind(
            "Quote",
            [
                {"create": {"text": "Ship it", "author": "Someone", "autoSelect": False, "clientId": client_id}},
                {"update": {"id": self.gID(self.quote.pk), "author": "Anonymous"}},
            ],
        )
        assert response["ok"] is True, response
        self.apply_ok(self.planned(response))
        created = Quote.objects.get(client_id=client_id)
        assert (created.text, created.author, created.auto_select) == ("Ship it", "Someone", False)

        last_viewed = datetime.datetime(2026, 12, 1, 9, tzinfo=datetime.UTC)
        Quote.objects.filter(pk=self.quote.pk).update(last_viewed=last_viewed)
        self.quote.refresh_from_db()
        delete_item = self.applied_item("Quote", [{"delete": self.target(self.quote)}])
        self.applied_item("Quote", [self.restore(delete_item)])
        restored = Quote.objects.get(pk=self.quote.pk)
        assert quote_handler.snapshot(restored) == quote_handler.snapshot(self.quote)
        assert (restored.client_id, restored.created_by, restored.last_viewed) == (
            self.quote.client_id,
            self.owner,
            last_viewed,
        )


class TestNewKindAccess(CalendarAndQuoteTestCase):
    KINDS = (
        ("Deadline", "deadline_manager", S.DEADLINE_WRITE, "Only users who can manage deadlines can access this"),
        ("Event", "event_manager", S.EVENT_WRITE, "Only users who can manage events can access this"),
        ("Quote", "quote_manager", S.QUOTE_WRITE, "Only users who can manage quotes can access this"),
    )

    def update_item(self, kind: str) -> dict:
        target = {"Deadline": self.deadline, "Event": self.event, "Quote": self.quote}[kind]
        return {"update": {"id": self.gID(target.pk)}}

    def test_plan_needs_the_kind_permission(self):
        for kind, manager, _scope, message in self.KINDS:
            for user in (self.user, self.task_manager, self.deadline_manager, self.event_manager, self.quote_manager):
                if user == getattr(self, manager):
                    continue
                self.force_login(user)
                content = self.query_check(
                    PLAN[kind],
                    variables=self.plan_data([self.update_item(kind)]),
                    assert_errors=True,
                )
                assert self.error_messages(content) == {message}, (kind, user)
            self.force_login(getattr(self, manager))
            assert self.planned(self.plan_kind(kind, [self.update_item(kind)])).kind == getattr(
                ChangeBatch.Kind,
                kind.upper(),
            )

    def test_token_needs_the_kind_scope_and_permission(self):
        for kind, manager, scope, message in self.KINDS:
            variables = self.plan_data([self.update_item(kind)])
            for scopes in ([], [S.PROJECT_READ, S.EVENT_READ, S.QUOTE_READ], [S.CHANGE_AUDIT_READ, S.TASK_WRITE]):
                content = self.token_request(PLAN[kind], scopes, variables, user=getattr(self, manager))
                assert self.error_messages(content) == {f"missing scope: {scope.value}"}, (kind, scopes)
            content = self.token_request(PLAN[kind], [scope], variables, user=self.task_manager)
            assert self.error_messages(content) == {message}
            content = self.token_request(PLAN[kind], [scope], variables, user=getattr(self, manager))
            assert "errors" not in content, content

            # Apply needs the kind's scope too
            batch_id = content["data"]["private"][f"plan{kind}Batch"]["result"]["id"]
            content = self.token_request(
                "mutation ($id: ID!) { private { applyChangeBatch(id: $id) { ok } } }",
                [S.TASK_WRITE],
                {"id": batch_id},
                user=getattr(self, manager),
            )
            assert self.error_messages(content) == {f"missing scope: {scope.value}"}

    def test_write_scopes_imply_read_scopes(self):
        for query, scope, read_scope in (
            ("query { private { allDeadlines { id clientId description } } }", S.DEADLINE_WRITE, S.PROJECT_READ),
            ("query { private { events { items { id clientId description } } } }", S.EVENT_WRITE, S.EVENT_READ),
            ("query { private { quotes { items { id clientId text autoSelect } } } }", S.QUOTE_WRITE, S.QUOTE_READ),
        ):
            for scopes in ([scope], [read_scope]):
                content = self.token_request(query, scopes, user=self.user)
                assert "errors" not in content, (query, scopes, content)
            content = self.token_request(query, [S.CHANGE_AUDIT_READ], user=self.user)
            assert self.error_messages(content) == {f"missing scope: {read_scope.value}"}

    def test_quote_read_exposes_quotes(self):
        content = self.token_request(
            "query { private { quotes { count items { id clientId text author autoSelect lastViewed } } } }",
            [S.QUOTE_READ],
            user=self.user,
        )
        assert content["data"]["private"]["quotes"] == {
            "count": 1,
            "items": [
                {
                    "id": self.gID(self.quote.pk),
                    "clientId": self.quote.client_id,
                    "text": self.quote.text,
                    "author": self.quote.author,
                    "autoSelect": True,
                    "lastViewed": None,
                },
            ],
        }
        # The stand-up stays session only
        content = self.token_request(
            'query { private { dailyStandup(date: "2026-12-01") { id } } }',
            [S.QUOTE_READ],
            user=self.user,
        )
        assert self.error_messages(content) == {"PrivateQuery.dailyStandup is not available to API tokens"}

    def test_audit_lists_the_new_kinds_for_their_managers(self):
        for kind, manager, _scope, _message in self.KINDS:
            self.force_login(getattr(self, manager))
            self.planned(self.plan_kind(kind, [self.update_item(kind)]))
        self.force_login(self.event_manager)
        content = self.query_check("query { private { changeBatches { items { kind } } } }")
        assert [item["kind"] for item in content["data"]["private"]["changeBatches"]["items"]] == ["EVENT"]
        self.force_login(self.superuser)
        content = self.query_check("query { private { changeBatches { items { kind } } } }")
        assert [item["kind"] for item in content["data"]["private"]["changeBatches"]["items"]] == [
            "QUOTE",
            "EVENT",
            "DEADLINE",
        ]


def test_permissions_exist(db):
    codenames = set(Permission.objects.values_list("codename", flat=True))
    assert {"manage_deadlines", "manage_events", "manage_quotes"} <= codenames
