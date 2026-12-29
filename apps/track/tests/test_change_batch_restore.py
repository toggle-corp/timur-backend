import datetime
import re
import typing
from unittest import mock

from django.db import connection
from django.utils import timezone
from ulid import ULID

from apps.project.models import Deadline, Project, ProjectRepository
from apps.track.change_batches.contract import contract_handler
from apps.track.change_batches.task import task_handler
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import ChangeBatch, ChangeBatchItem, Contract, Task
from apps.track.tests.test_change_batches import ChangeBatchTestCase, new_client_id
from apps.user.factories import UserFactory

State = ChangeBatch.State
Kind = ChangeBatch.Kind
Action = ChangeBatchItem.Action

CHANGE_BATCH_ITEMS = """
    query ($filters: ChangeBatchItemFilter) {
      private {
        changeBatchItems(filters: $filters) {
          count
          items {
            id
            action
            targetId
            restoresItemId
            restoredByItemId
          }
        }
      }
    }
"""


def set_sequence(model, value: int):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT setval(pg_get_serial_sequence(%s, 'id'), %s)",
            [model._meta.db_table, value],
        )


class RestoreTestCase(ChangeBatchTestCase):
    def time_entry(self, task: Task):
        return TimeEntryFactory.create(user=self.user, task=task, date="2026-12-01", client_id=new_client_id())

    def deadline(self, contract: Contract) -> Deadline:
        return Deadline.objects.create(
            name="Release",
            project=contract.project,
            contract=contract,
            start_date=datetime.date(2026, 12, 1),
            end_date=datetime.date(2026, 12, 31),
            **self.ur_kwargs,
        )

    def applied(self, response: dict) -> ChangeBatch:
        batch = self.planned(response)
        result = self.apply(batch.pk)
        assert result["ok"] is True, result
        batch.refresh_from_db()
        return batch

    def delete_item(self, batch: ChangeBatch, index: int = 0) -> ChangeBatchItem:
        return batch.items.get(index=index)

    @staticmethod
    def restore(item: ChangeBatchItem) -> dict:
        return {"restore": {"itemId": str(item.pk)}}


class TestTaskDeleteAndRestore(RestoreTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.task_manager)

    def test_delete_blocked_while_time_entries_reference_the_task(self):
        for _ in range(2):
            self.time_entry(self.task)
        response = self.plan_task([{"delete": self.target(self.task)}, {"delete": self.target(self.task_2)}])
        assert self.errors(response) == [
            (0, "id", ["The task can't be deleted while other records reference it: 2 time entries."]),
        ]
        assert not ChangeBatch.objects.exists()

        # A task without time entries, archived or not, can be deleted
        batch = self.applied(
            self.plan_task([{"delete": self.target(self.task_2)}, {"delete": self.target(self.archived_task)}]),
        )
        assert list(Task.objects.filter(pk__in=(self.task_2.pk, self.archived_task.pk))) == []
        item = self.delete_item(batch)
        assert (item.action, item.target_id, item.after) == (Action.DELETE, self.task_2.pk, None)
        assert item.before == {
            **task_handler.snapshot(self.task_2),
            "createdBy": str(self.owner.pk),
            "createdAt": self.task_2.created_at.isoformat(),
            "repository": None,
        }

    def test_dependents_checked_again_on_apply(self):
        batch = self.planned(self.plan_task([{"delete": self.target(self.task)}]))
        self.time_entry(self.task)
        response = self.apply(batch.pk)
        assert response["errors"] == [
            {
                "index": 0,
                "field": "id",
                "messages": ["The task can't be deleted while other records reference it: 1 time entry."],
            },
        ]
        assert response["result"]["state"] == "FAILED"
        assert Task.objects.filter(pk=self.task.pk).exists()

    def test_round_trip(self):
        task = self.task_2
        created_at = timezone.now() - datetime.timedelta(days=30)
        Task.objects.filter(pk=task.pk).update(created_at=created_at)
        task.refresh_from_db()
        delete_batch = self.applied(self.plan_task([{"delete": self.target(task)}]))
        delete_item = self.delete_item(delete_batch)

        response = self.plan_task([self.restore(delete_item)])
        assert response["ok"] is True, response
        expected_after = {
            **task_handler.snapshot(task),
            "createdBy": str(self.owner.pk),
            "createdAt": created_at.isoformat(),
            "repository": None,
        }
        assert response["result"]["items"] == [
            {
                "index": 0,
                "action": "RESTORE",
                "targetId": self.gID(task.pk),
                "userId": None,
                "before": None,
                "after": expected_after,
            },
        ]
        restore_batch = self.planned(response)
        # Planning writes nothing
        assert not Task.objects.filter(pk=task.pk).exists()

        response = self.apply(restore_batch.pk)
        assert response["ok"] is True, response
        assert response["result"]["createdTargets"] == []
        restored = Task.objects.get(pk=task.pk)
        assert task_handler.snapshot(restored) == task_handler.snapshot(task)
        assert (restored.client_id, restored.created_by, restored.created_at) == (
            task.client_id,
            self.owner,
            created_at,
        )
        assert restored.modified_by == self.task_manager
        restore_item = self.delete_item(restore_batch)
        assert (restore_item.action, restore_item.target_id, restore_item.restores_item_id) == (
            Action.RESTORE,
            task.pk,
            delete_item.pk,
        )

        # The row is back, so it can be deleted and restored again through a new delete item
        second_delete = self.delete_item(self.applied(self.plan_task([{"delete": self.target(restored)}])))
        self.applied(self.plan_task([self.restore(second_delete)]))
        assert Task.objects.filter(pk=task.pk).exists()

    def test_round_trip_keeps_the_epic_code(self):
        Task.objects.filter(pk=self.task_2.pk).update(epic_code="E05")
        delete_batch = self.applied(self.plan_task([{"delete": self.target(self.task_2)}]))
        self.applied(self.plan_task([self.restore(self.delete_item(delete_batch))]))
        assert Task.objects.get(pk=self.task_2.pk).epic_code == "E05"

    def test_restore_of_a_task_deleted_before_epic_codes(self):
        delete_batch = self.applied(self.plan_task([{"delete": self.target(self.task_2)}]))
        item = self.delete_item(delete_batch)
        del item.before["epicCode"]
        item.save(update_fields=("before",))
        self.applied(self.plan_task([self.restore(item)]))
        assert Task.objects.get(pk=self.task_2.pk).epic_code is None

    def test_round_trip_of_out_of_bounds_estimated_hours(self):
        """
        A task saved outside batches can hold estimated hours a batch item can't set: deleting and restoring it keeps
        them
        """
        Task.objects.filter(pk=self.task_2.pk).update(estimated_hours=1e23)
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(self.task_2)}])))
        self.applied(self.plan_task([self.restore(delete_item)]))
        assert Task.objects.get(pk=self.task_2.pk).estimated_hours == 1e23

    def test_double_restore_rejected(self):
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(self.task_2)}])))
        response = self.plan_task([self.restore(delete_item), self.restore(delete_item)])
        assert self.errors(response) == [
            (1, "itemId", ["The delete item is already restored by another item of this batch."]),
        ]

        # Two planned restores of one delete item: the second fails on apply
        first = self.planned(self.plan_task([self.restore(delete_item)]))
        second = self.planned(self.plan_task([self.restore(delete_item)]))
        assert self.apply(first.pk)["ok"] is True
        response = self.apply(second.pk)
        assert response["errors"] == [
            {"index": 0, "field": "itemId", "messages": ["The delete item is already restored."]},
        ]
        assert response["result"]["state"] == "FAILED"

        response = self.plan_task([self.restore(delete_item)])
        assert self.errors(response) == [(0, "itemId", ["The delete item is already restored."])]

    def test_row_exists_rejected(self):
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(self.task_2)}])))
        batch = self.planned(self.plan_task([self.restore(delete_item)]))
        TaskFactory.create(pk=self.task_2.pk, contract=self.contract, **self.ur_kwargs)
        message = ["The task exists. Only a deleted task can be restored."]
        assert self.errors(self.plan_task([self.restore(delete_item)])) == [(0, "itemId", message)]
        response = self.apply(batch.pk)
        assert response["errors"] == [{"index": 0, "field": "itemId", "messages": message}]

    def test_concurrent_insert_fails_batch(self):
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(self.task_2)}])))
        batch = self.planned(self.plan_task([self.restore(delete_item)]))
        # A concurrent write takes the id after this apply's check
        TaskFactory.create(pk=self.task_2.pk, contract=self.contract, **self.ur_kwargs)
        load = task_handler.load_restore_sources

        def load_without_existing(*args, **kwargs):
            sources = load(*args, **kwargs)
            sources.existing_target_ids = set()
            return sources

        with mock.patch.object(task_handler, "load_restore_sources", side_effect=load_without_existing):
            response = self.apply(batch.pk)
        expected = [
            {"index": 0, "field": "itemId", "messages": ["The task could not be restored: its id or client id is in use."]},
        ]
        assert response["errors"] == expected
        batch.refresh_from_db()
        assert (batch.state, batch.failure) == (State.FAILED, expected)

    def test_client_id_in_use_rejected(self):
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(self.task_2)}])))
        TaskFactory.create(contract=self.contract, client_id=self.task_2.client_id, **self.ur_kwargs)
        assert self.errors(self.plan_task([self.restore(delete_item)])) == [
            (0, "clientId", ["A task with this client id already exists."]),
        ]

    def test_parent_rules(self):
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(self.task_2)}])))
        batch = self.planned(self.plan_task([self.restore(delete_item)]))
        Contract.objects.filter(pk=self.contract.pk).update(is_archived=True)
        message = ["The contract is archived."]
        assert self.errors(self.plan_task([self.restore(delete_item)])) == [(0, "contract", message)]
        response = self.apply(batch.pk)
        assert response["errors"] == [{"index": 0, "field": "contract", "messages": message}]

        # A contract that no longer exists
        contract = ContractFactory.create(project=self.project, **self.ur_kwargs)
        task = TaskFactory.create(contract=contract, **self.ur_kwargs)
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(task)}])))
        Contract.objects.filter(pk=contract.pk).delete()
        assert self.errors(self.plan_task([self.restore(delete_item)])) == [
            (0, "contract", [f'Invalid pk "{contract.pk}" - object does not exist.']),
        ]

    def test_only_applied_delete_items_of_the_kind(self):
        planned_delete = self.planned(self.plan_task([{"delete": self.target(self.task_2)}]))
        archive = self.applied(self.plan_task([{"archive": self.target(self.task)}]))
        self.force_login(self.superuser)
        contract_delete = self.applied(self.plan_contract([{"delete": self.target(self.contract_2)}]))
        response = self.plan_task(
            [
                self.restore(self.delete_item(planned_delete)),
                self.restore(self.delete_item(archive)),
                self.restore(self.delete_item(contract_delete)),
                {"restore": {"itemId": "999999"}},
                {"restore": {"itemId": "x"}},
            ],
        )
        assert self.errors(response) == [
            (0, "itemId", ["The delete item's batch is not applied."]),
            (1, "itemId", ["Only a delete item can be restored."]),
            (2, "itemId", ["Delete item not found."]),
            (3, "itemId", ["Delete item not found."]),
            (4, "itemId", ["Delete item not found."]),
        ]

    def test_restore_from_an_older_snapshot(self):
        # A delete item stored before deletes snapshotted the creator, the creation time and the client id
        values = task_handler.snapshot(self.task_2)
        values.pop("clientId")
        batch = ChangeBatch.objects.create(
            kind=Kind.TASK,
            actor=self.task_manager,
            auth_method=ChangeBatch.AuthMethod.SESSION,
            reason="Old delete",
            state=State.APPLIED,
        )
        delete_item = ChangeBatchItem.objects.create(
            batch=batch,
            index=0,
            kind=Kind.TASK,
            action=Action.DELETE,
            target_id=self.task_2.pk,
            before=values,
        )
        Task.objects.filter(pk=self.task_2.pk).delete()

        before_plan = timezone.now()
        response = self.plan_task([self.restore(delete_item)])
        assert response["ok"] is True, response
        after = response["result"]["items"][0]["after"]
        assert after["createdBy"] == str(self.task_manager.pk)
        ULID.from_str(after["clientId"])
        assert self.apply(response["result"]["id"])["ok"] is True

        restored = Task.objects.get(pk=self.task_2.pk)
        assert (restored.name, restored.contract_id, restored.estimated_hours) == (
            self.task_2.name,
            self.contract.pk,
            self.task_2.estimated_hours,
        )
        # The values the plan stored, not new ones
        assert (restored.client_id, restored.created_at.isoformat()) == (after["clientId"], after["createdAt"])
        assert restored.created_at >= before_plan
        assert (restored.created_by, restored.modified_by) == (self.task_manager, self.task_manager)

    def test_creator_who_no_longer_exists_is_replaced(self):
        creator = UserFactory.create()
        task = TaskFactory.create(contract=self.contract, created_by=creator, modified_by=creator)
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(task)}])))
        creator.delete()
        self.applied(self.plan_task([self.restore(delete_item)]))
        assert Task.objects.get(pk=task.pk).created_by == self.task_manager

    def test_sequence_works_after_a_restore(self):
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(self.task_2)}])))
        # A sequence behind the restored id
        set_sequence(Task, 1)
        self.applied(self.plan_task([self.restore(delete_item)]))
        created = [TaskFactory.create(contract=self.contract, **self.ur_kwargs) for _ in range(3)]
        assert all(task.pk > self.task_2.pk for task in created)

        # A restored id below the sequence leaves it as it is
        last = created[-1]
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(self.task_2)}])))
        self.applied(self.plan_task([self.restore(delete_item)]))
        assert TaskFactory.create(contract=self.contract, **self.ur_kwargs).pk == last.pk + 1

    def test_change_batch_items(self):
        delete_batch = self.applied(
            self.plan_task([{"delete": self.target(self.task_2)}, {"delete": self.target(self.archived_task)}]),
        )
        restored_item, open_item = self.delete_item(delete_batch, 0), self.delete_item(delete_batch, 1)
        planned_restore = self.planned(self.plan_task([self.restore(open_item)]))
        restore_batch = self.applied(self.plan_task([self.restore(restored_item)]))
        restore_item = self.delete_item(restore_batch)

        def items(filters: dict) -> list[dict]:
            content = self.query_check(CHANGE_BATCH_ITEMS, variables={"filters": filters})
            return content["data"]["private"]["changeBatchItems"]["items"]

        assert items({"action": "DELETE", "restorable": True}) == [
            {
                "id": self.gID(open_item.pk),
                "action": "DELETE",
                "targetId": self.gID(self.archived_task.pk),
                "restoresItemId": None,
                "restoredByItemId": None,
            },
        ]
        assert items({"batch": self.gID(delete_batch.pk)}) == [
            {
                "id": self.gID(open_item.pk),
                "action": "DELETE",
                "targetId": self.gID(self.archived_task.pk),
                "restoresItemId": None,
                "restoredByItemId": None,
            },
            {
                "id": self.gID(restored_item.pk),
                "action": "DELETE",
                "targetId": self.gID(self.task_2.pk),
                "restoresItemId": None,
                "restoredByItemId": self.gID(restore_item.pk),
            },
        ]
        assert items({"action": "RESTORE"}) == [
            {
                "id": self.gID(item.pk),
                "action": "RESTORE",
                "targetId": self.gID(target.pk),
                "restoresItemId": self.gID(source.pk),
                "restoredByItemId": None,
            }
            for item, target, source in (
                (self.delete_item(restore_batch), self.task_2, restored_item),
                (self.delete_item(planned_restore), self.archived_task, open_item),
            )
        ]
        assert self.gID(restored_item.pk) in {item["id"] for item in items({"restorable": False})}


class TestContractDeleteAndRestore(RestoreTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.contract_manager)

    def test_delete_blocked_while_referenced(self):
        # self.contract has tasks, an archived one included
        self.deadline(self.contract_2)
        self.time_entry(self.task)
        self.time_entry(self.task_2)
        free = ContractFactory.create(project=self.project, **self.ur_kwargs)
        response = self.plan_contract(
            [
                {"delete": self.target(self.contract)},
                {"delete": self.target(self.contract_2)},
                {"delete": self.target(free)},
            ],
        )
        assert self.errors(response) == [
            (0, "id", ["The contract can't be deleted while other records reference it: 3 tasks, 2 time entries."]),
            (1, "id", ["The contract can't be deleted while other records reference it: 1 deadline."]),
        ]
        batch = self.applied(
            self.plan_contract([{"delete": self.target(free)}, {"delete": self.target(self.archived_contract)}]),
        )
        assert not Contract.objects.filter(pk__in=(free.pk, self.archived_contract.pk)).exists()
        assert self.delete_item(batch).before == contract_handler.full_snapshot(free)

    def test_round_trip_of_out_of_bounds_total_estimated_hours(self):
        Contract.objects.filter(pk=self.archived_contract.pk).update(total_estimated_hours=1e23)
        delete_item = self.delete_item(self.applied(self.plan_contract([{"delete": self.target(self.archived_contract)}])))
        self.applied(self.plan_contract([self.restore(delete_item)]))
        assert Contract.objects.get(pk=self.archived_contract.pk).total_estimated_hours == 1e23

    def test_round_trip_and_parent_rules(self):
        delete_item = self.delete_item(self.applied(self.plan_contract([{"delete": self.target(self.archived_contract)}])))
        Project.objects.filter(pk=self.project.pk).update(is_archived=True)
        assert self.errors(self.plan_contract([self.restore(delete_item)])) == [
            (0, "project", ["The project is archived."]),
        ]
        Project.objects.filter(pk=self.project.pk).update(is_archived=False)
        self.applied(self.plan_contract([self.restore(delete_item)]))
        restored = Contract.objects.get(pk=self.archived_contract.pk)
        assert contract_handler.snapshot(restored) == contract_handler.snapshot(self.archived_contract)
        assert restored.is_archived is True
        assert (restored.created_by, restored.created_at, restored.modified_by) == (
            self.owner,
            self.archived_contract.created_at,
            self.contract_manager,
        )

    def test_task_restore_needs_the_kind_permission(self):
        self.force_login(self.superuser)
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(self.task_2)}])))
        self.force_login(self.contract_manager)
        # The contract kind doesn't see task delete items
        assert self.errors(self.plan_contract([self.restore(delete_item)])) == [
            (0, "itemId", ["Delete item not found."]),
        ]


class TestRestoreKeepsEveryField(RestoreTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.superuser)

    def full_contract(self, **kwargs) -> Contract:
        values = {
            "slug": "app2026",
            "kind": Contract.Kind.FIXED_PRICE,
            "status": Contract.Status.ACTIVE,
            "start_date": datetime.date(2026, 1, 1),
            "end_date": datetime.date(2026, 12, 31),
            "actual_hours": 120.5,
            "is_catch_all": True,
            "scope": "Booking app",
            "out_of_scope": "Payments",
            "definition_of_done": "Live",
            "client_expectations": "Weekly calls",
            "notes": "Renewed yearly",
        }
        return ContractFactory.create(project=self.project, **self.ur_kwargs, **values, **kwargs)

    @staticmethod
    def values(instance) -> dict:
        return {
            field.attname: getattr(instance, field.attname)
            for field in instance._meta.concrete_fields
            if field.name not in ("modified_at", "modified_by")
        }

    def test_delete_items_hold_every_field(self):
        for handler, instance in ((contract_handler, self.contract), (task_handler, self.task)):
            stored = {re.sub(r"([A-Z])", r"_\1", key).lower() for key in handler.full_snapshot(instance)}
            fields = {field.name for field in instance._meta.concrete_fields}
            assert fields - stored == {"id", "modified_at", "modified_by"}, instance

    def test_contract(self):
        for contract in (self.full_contract(), ContractFactory.create(project=self.project, **self.ur_kwargs)):
            contract.refresh_from_db()
            delete_item = self.delete_item(self.applied(self.plan_contract([{"delete": self.target(contract)}])))
            self.applied(self.plan_contract([self.restore(delete_item)]))
            assert self.values(Contract.objects.get(pk=contract.pk)) == self.values(contract)

    def test_contract_whose_slug_is_used_again(self):
        contract = self.full_contract()
        delete_item = self.delete_item(self.applied(self.plan_contract([{"delete": self.target(contract)}])))
        batch = self.planned(self.plan_contract([self.restore(delete_item)]))
        ContractFactory.create(project=self.project, slug=contract.slug, **self.ur_kwargs)
        message = ["Another contract of the project has this slug."]
        assert self.errors(self.plan_contract([self.restore(delete_item)])) == [(0, "slug", message)]
        assert self.apply(batch.pk)["errors"] == [{"index": 0, "field": "slug", "messages": message}]

    def test_contract_deleted_before_the_fields_were_kept(self):
        contract = self.full_contract()
        delete_item = self.delete_item(self.applied(self.plan_contract([{"delete": self.target(contract)}])))
        kept = {"name", "project", "description", "totalEstimatedHours", "isArchived", "clientId", "createdBy", "createdAt"}
        delete_item.before = {key: value for key, value in delete_item.before.items() if key in kept}
        delete_item.save()
        self.applied(self.plan_contract([self.restore(delete_item)]))
        restored = Contract.objects.get(pk=contract.pk)
        assert (restored.name, restored.slug, restored.status, restored.scope) == (contract.name, None, None, "")

    def test_task_repository(self):
        repository = ProjectRepository.objects.create(
            project=self.project,
            url="https://github.com/org/api",
            **self.ur_kwargs,
        )
        self.task_2.repository = repository
        self.task_2.save()
        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(self.task_2)}])))
        self.applied(self.plan_task([self.restore(delete_item)]))
        assert Task.objects.get(pk=self.task_2.pk).repository == repository

        delete_item = self.delete_item(self.applied(self.plan_task([{"delete": self.target(self.task_2)}])))
        batch = self.planned(self.plan_task([self.restore(delete_item)]))
        repository.delete()
        assert self.apply(batch.pk)["ok"] is True
        assert batch.items.get().after["repository"] is None
        assert Task.objects.get(pk=self.task_2.pk).repository is None
