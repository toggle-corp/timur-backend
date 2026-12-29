import contextlib
import types
import typing
from unittest import mock

from django.db import transaction

from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import Task, TimeEntry
from apps.user.factories import UserFactory
from main.tests import TestCase, TransactionTestCase

UPDATE_TIME_ENTRY = """
    mutation MyMutation($id: ID!, $data: TimeEntryUpdateInput!) {
      private {
        updateTimeEntry(id: $id, data: $data) {
          ok
          errors
          result {
            id
            taskId
            duration
            description
          }
        }
      }
    }
"""

BULK_TIME_ENTRY = """
    mutation MyMutation($items: [TimeEntryBulkCreateInput!]) {
      private {
        bulkTimeEntry(items: $items) {
          errors
          results {
            id
            taskId
            duration
            description
          }
        }
      }
    }
"""

CUD_TIME_ENTRY = """
    mutation MyMutation($updateItems: [TimeEntryBulkUpdateInput!]) {
      private {
        cudTimeEntry(updateItems: $updateItems) {
          errors
          updateItems {
            id
            taskId
            duration
            description
          }
        }
      }
    }
"""


def not_found_error(client_id: str | None) -> dict:
    return {
        "client_id": client_id,
        "field": "nonFieldErrors",
        "messages": "Could not update because instance not found",
        "object_errors": None,
        "array_errors": None,
    }


@contextlib.contextmanager
def concurrent_change_before_update_transaction(change: typing.Callable[[], typing.Any]):
    """
    Runs `change` once, right before the mutation helpers open their first transaction: after the mutation resolved
    and read the row, as a concurrent writer that commits in that window
    """
    real_atomic = transaction.atomic
    pending = [change]

    def atomic(*args, **kwargs):
        while pending:
            pending.pop()()
        return real_atomic(*args, **kwargs)

    with mock.patch("utils.strawberry.mutations.transaction", types.SimpleNamespace(atomic=atomic)):
        yield
    assert not pending, "The change didn't run"


def create_tasks(user, count: int) -> list[Task]:
    ur_kwargs = dict(created_by=user, modified_by=user)
    project = ProjectFactory.create(
        project_client=ClientFactory.create(**ur_kwargs),
        contractor=ContractorFactory.create(**ur_kwargs),
        **ur_kwargs,
    )
    contract = ContractFactory.create(project=project, **ur_kwargs)
    return TaskFactory.create_batch(count, contract=contract, **ur_kwargs)


def create_time_entry(user, task: Task) -> TimeEntry:
    return TimeEntryFactory.create(
        user=user,
        task=task,
        date="2021-01-02",
        type=TimeEntry.Type.DEVELOPMENT,
        description="Old description",
        status=TimeEntry.Status.DOING,
        duration=30,
    )


class TestTimeEntryUpdateConcurrentChange(TestCase):
    """
    A change committed between the read of a time entry and the update of the same entry: the update applies on top
    of it, and an entry deleted by it is not created again
    """

    @classmethod
    @typing.override
    def setUpClass(cls):
        super().setUpClass()
        cls.user = UserFactory.create()
        cls.task, cls.other_task = create_tasks(cls.user, 2)

    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.user)
        self.time_entry = create_time_entry(self.user, self.task)

    def move_to_other_task(self):
        TimeEntry.objects.filter(pk=self.time_entry.pk).update(task=self.other_task, duration=90)

    def delete(self):
        TimeEntry.objects.filter(pk=self.time_entry.pk).delete()

    def assert_moved_with_new_description(self, task: Task | None = None):
        self.time_entry.refresh_from_db()
        assert self.time_entry.task_id == (task or self.other_task).pk
        assert self.time_entry.duration == 90
        assert self.time_entry.description == "New description"

    def assert_still_deleted(self):
        assert not TimeEntry.objects.filter(pk=self.time_entry.pk).exists()
        assert not TimeEntry.objects.filter(client_id=self.time_entry.client_id).exists()

    # updateTimeEntry
    def _update(self) -> dict:
        content = self.query_check(
            UPDATE_TIME_ENTRY,
            variables={"id": self.gID(self.time_entry.pk), "data": {"description": "New description"}},
        )
        return content["data"]["private"]["updateTimeEntry"]

    def test_update_time_entry_keeps_concurrent_task_move(self):
        with concurrent_change_before_update_transaction(self.move_to_other_task):
            resp_data = self._update()
        assert resp_data["ok"] is True, resp_data
        assert resp_data["result"] == {
            "id": self.gID(self.time_entry.pk),
            "taskId": self.gID(self.other_task.pk),
            "duration": 90,
            "description": "New description",
        }
        self.assert_moved_with_new_description()

    def test_update_time_entry_of_concurrently_deleted_entry_is_not_found(self):
        with concurrent_change_before_update_transaction(self.delete):
            resp_data = self._update()
        assert resp_data == {"ok": False, "errors": not_found_error(None), "result": None}
        self.assert_still_deleted()

    # bulkTimeEntry: items carry the task, date and status. The values the client sends win, the others are kept
    def _bulk(self) -> dict:
        content = self.query_check(
            BULK_TIME_ENTRY,
            variables={
                "items": [
                    {
                        "id": self.gID(self.time_entry.pk),
                        "clientId": self.time_entry.client_id,
                        "task": self.gID(self.task.pk),
                        "date": "2021-01-02",
                        "status": self.genum(TimeEntry.Status.DOING),
                        "description": "New description",
                    },
                ],
            },
        )
        return content["data"]["private"]["bulkTimeEntry"]

    def test_bulk_time_entry_keeps_concurrent_change_of_unsent_fields(self):
        with concurrent_change_before_update_transaction(self.move_to_other_task):
            resp_data = self._bulk()
        assert resp_data["errors"] == [], resp_data
        assert resp_data["results"] == [
            {
                "id": self.gID(self.time_entry.pk),
                "taskId": self.gID(self.task.pk),
                "duration": 90,
                "description": "New description",
            },
        ]
        self.assert_moved_with_new_description(task=self.task)

    def test_bulk_time_entry_of_concurrently_deleted_entry_is_not_found(self):
        with concurrent_change_before_update_transaction(self.delete):
            resp_data = self._bulk()
        assert resp_data == {"errors": [not_found_error(self.time_entry.client_id)], "results": []}
        self.assert_still_deleted()

    # cudTimeEntry
    def _cud(self) -> dict:
        content = self.query_check(
            CUD_TIME_ENTRY,
            variables={
                "updateItems": [{"clientId": self.time_entry.client_id, "description": "New description"}],
            },
        )
        return content["data"]["private"]["cudTimeEntry"]

    def test_cud_time_entry_keeps_concurrent_task_move(self):
        with concurrent_change_before_update_transaction(self.move_to_other_task):
            resp_data = self._cud()
        assert resp_data["errors"] == [], resp_data
        assert resp_data["updateItems"] == [
            {
                "id": self.gID(self.time_entry.pk),
                "taskId": self.gID(self.other_task.pk),
                "duration": 90,
                "description": "New description",
            },
        ]
        self.assert_moved_with_new_description()

    def test_cud_time_entry_of_concurrently_deleted_entry_is_not_found(self):
        with concurrent_change_before_update_transaction(self.delete):
            resp_data = self._cud()
        assert resp_data == {"errors": [not_found_error(self.time_entry.client_id)], "updateItems": []}
        self.assert_still_deleted()


class TestTimeEntryUpdateWaitsForLockedRow(TransactionTestCase):
    """
    Another transaction holds the row lock of a time entry while the owner updates it
    """

    @typing.override
    def setUp(self):
        super().setUp()
        self.user = UserFactory.create()
        self.task, self.other_task = create_tasks(self.user, 2)
        self.time_entry = create_time_entry(self.user, self.task)
        self.force_login(self.user)

    def _update(self) -> dict:
        content = self.query_check(
            UPDATE_TIME_ENTRY,
            variables={"id": self.gID(self.time_entry.pk), "data": {"description": "New description"}},
        )
        return content["data"]["private"]["updateTimeEntry"]

    def test_update_waits_and_keeps_task_move(self):
        def move(entry: TimeEntry):
            entry.task = self.other_task
            entry.save(update_fields=("task",))

        thread = self.hold_row_lock(self.time_entry, move)
        resp_data = self._update()
        thread.join(30)
        assert resp_data["ok"] is True, resp_data
        self.time_entry.refresh_from_db()
        assert self.time_entry.task_id == self.other_task.pk
        assert self.time_entry.description == "New description"

    def test_update_waits_and_does_not_recreate_deleted_entry(self):
        thread = self.hold_row_lock(self.time_entry, lambda entry: entry.delete())
        resp_data = self._update()
        thread.join(30)
        assert resp_data == {"ok": False, "errors": not_found_error(None), "result": None}
        assert not TimeEntry.objects.filter(pk=self.time_entry.pk).exists()
