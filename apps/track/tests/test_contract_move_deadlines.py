import typing
from unittest import mock

from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.api_token.scopes import ApiTokenScope
from apps.common import tasks as common_tasks
from apps.project.models import Deadline
from apps.track.change_batches.deadline import deadline_handler
from apps.track.models import ChangeBatch
from apps.track.tests.test_calendar_and_quote_batches import CalendarAndQuoteTestCase, Pending
from apps.track.tests.test_change_batches import user_with_perms

S = ApiTokenScope
State = ChangeBatch.State

RESULT = """
    ok
    errors { index field messages }
    result {
      id
      state
      itemCount
      items { id index kind action targetId before after causedByItemId }
    }
"""

PLAN_CONTRACT = f"""
    mutation ($data: ContractBatchPlanInput!) {{
      private {{
        planContractBatch(data: $data) {{ {RESULT} }}
      }}
    }}
"""

APPLY = f"""
    mutation ($id: ID!) {{
      private {{
        applyChangeBatch(id: $id) {{ {RESULT} }}
      }}
    }}
"""

ITEMS = """
    query ($filters: ChangeBatchItemFilter) {
      private {
        changeBatchItems(filters: $filters, order: {id: ASC}) {
          items { kind targetId causedByItemId }
        }
      }
    }
"""

DEADLINE_DENIED = "Only users who can manage deadlines can access this"
DEADLINE_ADDED = "A deadline was added to the contract after the batch was planned."


class TestContractMoveCarriesDeadlines(CalendarAndQuoteTestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        super().setUpTestData()
        cls.mover = user_with_perms("manage_contracts", "manage_deadlines")

    @typing.override
    def setUp(self):
        super().setUp()
        # `self.deadline` is in `self.contract`
        self.archived_deadline = self.new_deadline(name="Old release", contract=self.contract, is_archived=True)
        self.other_contract_deadline = self.new_deadline(name="Other", contract=self.contract_2)
        self.project_deadline = self.new_deadline(name="Project only")
        self.force_login(self.mover)

    def move_variables(self, contract=None) -> dict:
        contract = contract or self.contract
        return self.plan_data([{"update": {"id": self.gID(contract.pk), "project": self.gID(self.project_2.pk)}}])

    def plan_move(self, contract=None) -> dict:
        return self.run_mutation(PLAN_CONTRACT, "planContractBatch", self.move_variables(contract))

    def apply_batch(self, batch: ChangeBatch) -> dict:
        with self.captureOnCommitCallbacks(execute=False):
            return self.run_mutation(APPLY, "applyChangeBatch", {"id": self.gID(batch.pk)})

    def test_move_takes_the_deadlines_along(self):
        moved = [self.deadline, self.archived_deadline]
        befores = [deadline_handler.snapshot(deadline) for deadline in moved]
        response = self.plan_move()
        assert response["ok"] is True, response
        batch = self.planned(response)
        contract_item = batch.items.get(index=0)
        items = response["result"]["items"]
        assert [(item["index"], item["kind"], item["action"], item["targetId"]) for item in items] == [
            (0, "CONTRACT", "UPDATE", self.gID(self.contract.pk)),
            (1, "DEADLINE", "UPDATE", self.gID(self.deadline.pk)),
            (2, "DEADLINE", "UPDATE", self.gID(self.archived_deadline.pk)),
        ]
        assert items[0]["causedByItemId"] is None
        for item, before in zip(items[1:], befores, strict=True):
            assert item["causedByItemId"] == self.gID(contract_item.pk)
            assert item["before"] == before
            assert item["after"] == {**before, "project": str(self.project_2.pk)}
        # Follow-on items don't count toward the item limit, but are in the batch's item count
        assert response["result"]["itemCount"] == 3
        assert list(contract_item.follow_on_items.order_by("index").values_list("kind", flat=True)) == [
            ChangeBatch.Kind.DEADLINE,
            ChangeBatch.Kind.DEADLINE,
        ]
        # Planning writes nothing
        assert Deadline.objects.filter(project=self.project_2).count() == 0

        with (
            mock.patch.object(common_tasks, "GoogleCalendar") as google_calendar,
            mock.patch.object(common_tasks.sync_change_batch_with_google_calendar, "delay") as delay,
        ):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                response = self.run_mutation(APPLY, "applyChangeBatch", {"id": self.gID(batch.pk)})
            assert response["ok"] is True, response
            # Nothing reaches Google, or the queue, inside the transaction
            assert google_calendar.call_count == 0
            assert delay.call_count == 0
            assert len(callbacks) == 1
            callbacks[0]()
        delay.assert_called_once_with("project.Deadline", sorted(deadline.pk for deadline in moved))
        assert [item["kind"] for item in response["result"]["items"]] == ["CONTRACT", "DEADLINE", "DEADLINE"]

        self.contract.refresh_from_db()
        assert self.contract.project == self.project_2
        for deadline in moved:
            deadline.refresh_from_db()
            assert deadline.project == self.project_2
            assert deadline.contract == self.contract
            assert deadline.google_calendar_sync_status == Pending
            assert deadline.modified_by == self.mover
        self.archived_deadline.refresh_from_db()
        assert self.archived_deadline.is_archived is True
        for deadline in (self.other_contract_deadline, self.project_deadline):
            deadline.refresh_from_db()
            assert deadline.project == self.project
            assert deadline.modified_by == self.owner

    def test_contract_without_deadlines_moves_alone(self):
        Deadline.objects.filter(contract=self.contract_2).update(contract=None)
        self.force_login(self.contract_manager)
        batch = self.planned(self.plan_move(self.contract_2))
        assert batch.items.count() == 1
        assert self.apply_batch(batch)["ok"] is True
        self.contract_2.refresh_from_db()
        assert self.contract_2.project == self.project_2

    def test_move_needs_the_deadline_permission(self):
        self.force_login(self.contract_manager)
        response = self.plan_move()
        assert self.errors(response) == [
            (
                0,
                "project",
                ["Moving the contract also moves its 2 deadlines. That needs the permission to manage deadlines."],
            ),
        ]
        assert not ChangeBatch.objects.exists()

    def test_token_move_needs_the_deadline_scope(self):
        content = self.token_request(PLAN_CONTRACT, [S.CONTRACT_WRITE], self.move_variables(), user=self.mover)
        response = content["data"]["private"]["planContractBatch"]
        assert self.errors(response) == [
            (0, "project", ["Moving the contract also moves its 2 deadlines. That needs the deadline:write scope."]),
        ]
        content = self.token_request(
            PLAN_CONTRACT,
            [S.CONTRACT_WRITE, S.DEADLINE_WRITE],
            self.move_variables(),
            user=self.mover,
        )
        response = content["data"]["private"]["planContractBatch"]
        assert response["ok"] is True, response

        # Apply checks the scope of the follow-on items' kind too
        variables = {"id": response["result"]["id"]}
        content = self.token_request(APPLY, [S.CONTRACT_WRITE], variables, user=self.mover)
        assert self.error_messages(content) == {"missing scope: deadline:write"}
        with self.captureOnCommitCallbacks(execute=False):
            content = self.token_request(APPLY, [S.CONTRACT_WRITE, S.DEADLINE_WRITE], variables, user=self.mover)
        assert content["data"]["private"]["applyChangeBatch"]["ok"] is True, content

    def test_apply_needs_the_deadline_permission(self):
        batch = self.planned(self.plan_move())
        self.mover.user_permissions.remove(Permission.objects.get(codename="manage_deadlines"))
        content = self.query_check(APPLY, variables={"id": self.gID(batch.pk)}, assert_errors=True)
        assert self.error_messages(content) == {DEADLINE_DENIED}
        batch.refresh_from_db()
        assert batch.state == State.PLANNED
        # Discard needs only the batch's kind
        assert self.discard(batch.pk)["ok"] is True

    def assert_failed(self, batch: ChangeBatch, errors: list[tuple]):
        response = self.apply_batch(batch)
        assert response["result"]["state"] == "FAILED"
        assert self.errors(response) == errors
        self.contract.refresh_from_db()
        assert self.contract.project == self.project
        assert not Deadline.objects.filter(project=self.project_2).exists()

    def test_deadline_added_after_planning_fails_the_batch(self):
        batch = self.planned(self.plan_move())
        self.new_deadline(name="Late", contract=self.contract)
        self.assert_failed(
            batch,
            [(0, "nonFieldErrors", ["A deadline was added to the contract after the batch was planned."])],
        )

    def test_deadline_moved_into_the_contract_after_planning_fails_the_batch(self):
        batch = self.planned(self.plan_move())
        Deadline.objects.filter(pk=self.other_contract_deadline.pk).update(contract=self.contract)
        self.assert_failed(
            batch,
            [(0, "nonFieldErrors", ["A deadline was added to the contract after the batch was planned."])],
        )

    def test_deadline_edited_after_planning_fails_the_batch(self):
        batch = self.planned(self.plan_move())
        Deadline.objects.filter(pk=self.archived_deadline.pk).update(name="Renamed")
        self.assert_failed(batch, [(2, "id", ["The deadline changed after the batch was planned."])])

    def test_deadline_detached_after_planning_fails_the_batch(self):
        batch = self.planned(self.plan_move())
        Deadline.objects.filter(pk=self.deadline.pk).update(contract=None)
        self.assert_failed(batch, [(1, "id", ["The deadline changed after the batch was planned."])])

    def test_deadline_deleted_after_planning_fails_the_batch(self):
        batch = self.planned(self.plan_move())
        Deadline.objects.filter(pk=self.deadline.pk).delete()
        self.assert_failed(batch, [(1, "id", ["The deadline was deleted after the batch was planned."])])

    def test_google_sync_between_plan_and_apply_doesnt_fail_the_batch(self):
        batch = self.planned(self.plan_move())
        Deadline.objects.filter(pk=self.deadline.pk).update(google_calendar_event_id="google-new")
        assert self.apply_batch(batch)["ok"] is True

    def test_apply_locks_the_deadlines_after_the_contracts(self):
        batch = self.planned(self.plan_move())
        with CaptureQueriesContext(connection) as queries:
            assert self.apply_batch(batch)["ok"] is True
        sqls = [query["sql"] for query in queries.captured_queries]
        contract_lock = next(
            i for i, sql in enumerate(sqls) if sql.startswith('SELECT "track_contract"') and "FOR UPDATE" in sql
        )
        deadline_lock = next(
            i for i, sql in enumerate(sqls) if sql.startswith('SELECT "project_deadline"') and "FOR UPDATE" in sql
        )
        assert contract_lock < deadline_lock
        assert 'ORDER BY "project_deadline"."id" ASC FOR UPDATE OF "project_deadline"' in sqls[deadline_lock]

    def test_follow_on_limit(self):
        with mock.patch.object(ChangeBatch, "MAX_FOLLOW_ON_ITEMS", 1):
            response = self.plan_move()
        assert self.errors(response) == [
            (
                None,
                "items",
                [
                    "The moved contracts have 2 deadlines, which move with them. A batch can move at most 1 deadlines"
                    " with its contracts.",
                ],
            ),
        ]

    def test_follow_on_item_is_not_a_restore_source(self):
        batch = self.planned(self.plan_move())
        assert self.apply_batch(batch)["ok"] is True
        follow_on = batch.items.get(index=1)
        self.force_login(self.superuser)
        for response in (
            self.plan_kind("Deadline", [self.restore(follow_on)]),
            self.plan_contract([self.restore(follow_on)]),
        ):
            assert self.errors(response) == [(0, "itemId", ["Delete item not found."])]

    def test_audit_shows_each_item_to_the_managers_of_its_kind(self):
        batch = self.planned(self.plan_move())
        assert self.apply_batch(batch)["ok"] is True
        contract_item = batch.items.get(index=0)
        contract_row = {"kind": "CONTRACT", "targetId": self.gID(self.contract.pk), "causedByItemId": None}
        deadline_rows = [
            {"kind": "DEADLINE", "targetId": self.gID(deadline.pk), "causedByItemId": self.gID(contract_item.pk)}
            for deadline in (self.deadline, self.archived_deadline)
        ]
        filters = {"batch": self.gID(batch.pk)}
        for user, expected in (
            (self.contract_manager, [contract_row]),
            (self.deadline_manager, deadline_rows),
            (self.mover, [contract_row, *deadline_rows]),
            (self.superuser, [contract_row, *deadline_rows]),
        ):
            self.force_login(user)
            content = self.query_check(ITEMS, variables={"filters": filters})
            assert content["data"]["private"]["changeBatchItems"]["items"] == expected, user
        # The kind filter uses the item's own kind
        self.force_login(self.superuser)
        content = self.query_check(ITEMS, variables={"filters": {**filters, "kind": "DEADLINE"}})
        assert content["data"]["private"]["changeBatchItems"]["items"] == deadline_rows
        # Batches stay listed by the batch's kind
        self.force_login(self.deadline_manager)
        content = self.query_check("query { private { changeBatches { items { id } } } }")
        assert content["data"]["private"]["changeBatches"]["items"] == []
