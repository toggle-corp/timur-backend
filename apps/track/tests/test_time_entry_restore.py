import datetime
import typing

from django.db import connection
from django.utils import timezone

from apps.track.change_batches.base import logger as base_logger
from apps.track.change_batches.time_entry import time_entry_handler
from apps.track.models import ChangeBatch, ChangeBatchItem, Task, TimeEntry
from apps.track.tests.test_batches import BatchTestCase, new_client_id

State = ChangeBatch.State
Action = ChangeBatchItem.Action


class TestTimeEntryRestore(BatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.manager)
        self.created_at = timezone.now() - datetime.timedelta(days=40)
        TimeEntry.objects.filter(pk=self.entry_to_delete.pk).update(
            created_at=self.created_at,
            duration_adjustment=-10,
            is_billable=False,
            billed_contract=self.task.contract,
        )
        self.entry_to_delete.refresh_from_db()

    def delete(self, entry: TimeEntry) -> ChangeBatchItem:
        batch = self.plan_ok([{"delete": {"id": self.gID(entry.pk)}}])
        assert self.apply(batch.pk)["ok"] is True
        return batch.items.get()

    @staticmethod
    def restore(item: ChangeBatchItem) -> dict:
        return {"restore": {"itemId": str(item.pk)}}

    @staticmethod
    def errors(response: dict) -> list[tuple]:
        return [(error["index"], error["field"], error["messages"]) for error in response["errors"]]

    def test_round_trip(self):
        entry = self.entry_to_delete
        delete_item = self.delete(entry)
        assert delete_item.before == {**time_entry_handler.snapshot(entry), "createdAt": self.created_at.isoformat()}

        response = self.plan([self.restore(delete_item)])
        assert response["ok"] is True, response
        assert response["result"]["items"] == [
            {
                "index": 0,
                "action": "RESTORE",
                "targetId": self.gID(entry.pk),
                "userId": self.gID(self.user_2.pk),
                "before": None,
                "after": delete_item.before,
            },
        ]
        assert self.apply(response["result"]["id"])["ok"] is True
        restored = TimeEntry.objects.get(pk=entry.pk)
        assert time_entry_handler.snapshot(restored) == time_entry_handler.snapshot(entry)
        assert (restored.user, restored.client_id, restored.created_at) == (self.user_2, entry.client_id, self.created_at)
        assert (restored.duration_adjustment, restored.is_billable) == (-10, False)
        restore_item = ChangeBatchItem.objects.get(action=Action.RESTORE)
        assert (restore_item.restores_item_id, restore_item.user_id) == (delete_item.pk, self.user_2.pk)

        response = self.plan([self.restore(delete_item)])
        assert self.errors(response) == [(0, "itemId", ["The delete item is already restored."])]

    def test_client_id_that_is_not_a_ulid(self):
        TimeEntry.objects.filter(pk=self.entry_to_delete.pk).update(client_id="client-id-from-an-old-app")
        delete_item = self.delete(self.entry_to_delete)
        response = self.plan([self.restore(delete_item)])
        assert response["ok"] is True, response
        assert self.apply(response["result"]["id"])["ok"] is True
        assert TimeEntry.objects.get(pk=self.entry_to_delete.pk).client_id == "client-id-from-an-old-app"

    def test_rejections(self):
        delete_item = self.delete(self.entry_to_delete)
        # The owner created another entry with the same client id
        other = TimeEntry.objects.create(
            user=self.user_2,
            task=self.task,
            date="2026-11-04",
            status=TimeEntry.Status.DONE,
            client_id=self.entry_to_delete.client_id,
        )
        assert self.errors(self.plan([self.restore(delete_item)])) == [
            (0, "clientId", ["The user already has a time entry with this client id."]),
        ]
        other.delete()

        Task.objects.filter(pk=self.task.pk).update(is_archived=True)
        assert self.errors(self.plan([self.restore(delete_item)])) == [(0, "task", ["The task is archived."])]
        Task.objects.filter(pk=self.task.pk).update(is_archived=False)

        TimeEntry.objects.create(
            pk=self.entry_to_delete.pk,
            user=self.user,
            task=self.task,
            date="2026-11-04",
            status=TimeEntry.Status.DONE,
            client_id=new_client_id(),
        )
        assert self.errors(self.plan([self.restore(delete_item)])) == [
            (0, "itemId", ["The time entry exists. Only a deleted time entry can be restored."]),
        ]

    def test_restore_from_an_older_snapshot(self):
        # A delete applied before deletes snapshotted the creation time
        delete_item = self.delete(self.entry_to_delete)
        ChangeBatchItem.objects.filter(pk=delete_item.pk).update(before=time_entry_handler.snapshot(self.entry_to_delete))
        before_plan = timezone.now()
        response = self.plan([self.restore(delete_item)])
        assert response["ok"] is True, response
        planned_created_at = response["result"]["items"][0]["after"]["createdAt"]
        assert self.apply(response["result"]["id"])["ok"] is True
        restored = TimeEntry.objects.get(pk=self.entry_to_delete.pk)
        assert restored.created_at.isoformat() == planned_created_at
        assert restored.created_at >= before_plan
        assert restored.client_id == self.entry_to_delete.client_id

    def test_delete_planned_before_deletes_snapshotted_the_creation_time(self):
        batch = self.plan_ok([{"delete": {"id": self.gID(self.entry_to_delete.pk)}}])
        item = batch.items.get()
        item.before = time_entry_handler.snapshot(self.entry_to_delete)
        item.save(update_fields=("before",))
        assert self.apply(batch.pk)["ok"] is True
        item.refresh_from_db()
        # Apply stores the values a restore needs
        assert item.before["createdAt"] == self.created_at.isoformat()

    def test_sequence_works_after_a_restore(self):
        delete_item = self.delete(self.entry_to_delete)
        with connection.cursor() as cursor:
            cursor.execute("SELECT setval(pg_get_serial_sequence('track_timeentry', 'id'), 1)")
        response = self.plan([self.restore(delete_item)])
        assert self.apply(response["result"]["id"])["ok"] is True
        batch = self.plan_ok([self.create_item(), self.create_item()])
        assert self.apply(batch.pk)["ok"] is True
        created_ids = list(batch.items.values_list("target_id", flat=True))
        assert min(created_ids) > max(self.entry.pk, self.entry_to_delete.pk)

    def test_restore_checks_the_kept_values(self):
        delete_item = self.delete(self.entry_to_delete)
        before = typing.cast("dict", delete_item.before)
        # Values that no valid entry holds: an adjustment past the duration, and an adjustment without a duration
        negative = {"duration": 30, "durationAdjustment": -31}
        invalid = [
            (negative, "Duration adjustment shouldn't generate negative duration"),
            (
                {"duration": None, "durationAdjustment": 10},
                "Duration needs to be defined before using Duration (Adjustment)",
            ),
        ]
        for values, message in invalid:
            ChangeBatchItem.objects.filter(pk=delete_item.pk).update(before={**before, **values})
            assert self.errors(self.plan([self.restore(delete_item)])) == [(0, "nonFieldErrors", [message])]

        # Apply checks them again
        ChangeBatchItem.objects.filter(pk=delete_item.pk).update(before=before)
        response = self.plan([self.restore(delete_item)])
        assert response["ok"] is True, response
        ChangeBatchItem.objects.filter(pk=delete_item.pk).update(before={**before, **negative})
        response = self.apply(response["result"]["id"])
        assert self.errors(response) == [(0, "nonFieldErrors", [invalid[0][1]])]
        assert not TimeEntry.objects.filter(pk=self.entry_to_delete.pk).exists()

    def test_malformed_snapshot_fails_apply(self):
        delete_item = self.delete(self.entry_to_delete)
        response = self.plan([self.restore(delete_item)])
        assert response["ok"] is True, response
        batch_id = response["result"]["id"]
        ChangeBatchItem.objects.filter(pk=delete_item.pk).update(
            before={**typing.cast("dict", delete_item.before), "createdAt": "not a time"},
        )
        with self.assertLogs(base_logger, level="ERROR") as logs:
            response = self.apply(batch_id)
        message = "The batch could not be applied because of an unexpected error. Plan a new batch."
        assert self.errors(response) == [(None, "nonFieldErrors", [message])]
        assert ChangeBatch.objects.get(pk=batch_id).state == State.FAILED
        exc_info = logs.records[-1].exc_info
        assert exc_info is not None
        assert isinstance(exc_info[1], ValueError)
        assert not TimeEntry.objects.filter(pk=self.entry_to_delete.pk).exists()
