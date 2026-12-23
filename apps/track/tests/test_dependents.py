import datetime
import typing
from unittest import mock

from django.contrib.auth.models import Permission
from ulid import ULID

from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.project.models import Deadline
from apps.standup.factories import DailyUserStandupFactory, QuoteFactory
from apps.standup.models import DailyUserStandup, Quote
from apps.track.change_batches.dependents import Dependents, count_dependents, reverse_relations
from apps.track.change_batches.time_entry import time_entry_handler
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import ChangeBatch, Contract, Task, TimeEntry
from apps.user.factories import UserFactory
from main.tests import TestCase

PLAN = """
    mutation ($data: TimeEntryBatchPlanInput!) {
      private {
        planTimeEntryBatch(data: $data) {
          ok
          errors { index field messages }
          result { id }
        }
      }
    }
"""

APPLY = """
    mutation ($id: ID!) {
      private {
        applyChangeBatch(id: $id) {
          ok
          errors { index field messages }
          result { state }
        }
      }
    }
"""


def as_text(result: dict[int, list[Dependents]]) -> dict[int, list[str]]:
    return {target_id: [str(item) for item in dependents] for target_id, dependents in result.items()}


class DependentsTestCase(TestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.user = UserFactory.create()
        cls.ur_kwargs = dict(created_by=cls.user, modified_by=cls.user)
        cls.project = ProjectFactory.create(
            project_client=ClientFactory.create(**cls.ur_kwargs),
            contractor=ContractorFactory.create(**cls.ur_kwargs),
            **cls.ur_kwargs,
        )

    def deadline(self, contract: Contract | None = None) -> Deadline:
        return Deadline.objects.create(
            name="Release",
            project=self.project,
            contract=contract,
            start_date=datetime.date(2026, 12, 1),
            end_date=datetime.date(2026, 12, 31),
            **self.ur_kwargs,
        )

    def time_entry(self, task: Task) -> TimeEntry:
        return TimeEntryFactory.create(user=self.user, task=task, date="2026-12-01", client_id=str(ULID()))


class TestCountDependents(DependentsTestCase):
    def test_hidden_relations_count(self):
        # Deadline.contract and TimeEntry.task have no reverse accessor
        assert {relation.related_model for relation in reverse_relations(Contract)} >= {Task, Deadline}
        assert TimeEntry in {relation.related_model for relation in reverse_relations(Task)}
        assert DailyUserStandup in {relation.related_model for relation in reverse_relations(Quote)}
        assert reverse_relations(TimeEntry) == []

    def test_contract(self):
        used, free = ContractFactory.create_batch(2, project=self.project, **self.ur_kwargs)
        TaskFactory.create_batch(2, contract=used, **self.ur_kwargs)
        # Archived tasks count too
        TaskFactory.create(contract=used, is_archived=True, **self.ur_kwargs)
        self.deadline(contract=used)
        assert as_text(count_dependents(Contract, [used.pk, free.pk])) == {used.pk: ["1 deadline", "3 tasks"]}

    def test_task(self):
        contract = ContractFactory.create(project=self.project, **self.ur_kwargs)
        used, free = TaskFactory.create_batch(2, contract=contract, **self.ur_kwargs)
        for _ in range(12):
            self.time_entry(used)
        assert as_text(count_dependents(Task, [used.pk, free.pk])) == {used.pk: ["12 time entries"]}

    def test_quote_used_by_a_standup(self):
        # DailyUserStandup.quote is SET_NULL, and still blocks
        used, free = QuoteFactory.create_batch(2, **self.ur_kwargs)
        DailyUserStandupFactory.create(date=datetime.date(2026, 12, 1), quote=used)
        assert as_text(count_dependents(Quote, [used.pk, free.pk])) == {used.pk: ["1 daily user standup"]}

    def test_no_ids(self):
        assert count_dependents(Contract, []) == {}


class TestDeleteCheck(DependentsTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        manager = UserFactory.create()
        manager.user_permissions.add(Permission.objects.get(codename="manage_all_time_entries"))
        self.force_login(manager)
        contract = ContractFactory.create(project=self.project, **self.ur_kwargs)
        self.task = TaskFactory.create(contract=contract, **self.ur_kwargs)
        self.entry = self.time_entry(self.task)

    def plan(self) -> dict:
        variables = {"data": {"reason": "Remove", "items": [{"delete": {"id": str(self.entry.pk)}}]}}
        return self.query_check(PLAN, variables=variables)["data"]["private"]["planTimeEntryBatch"]

    def test_plan_and_apply_check_dependents(self):
        blocked = {self.entry.pk: [Dependents(DailyUserStandup, 2)]}
        message = "The time entry can't be deleted while other records reference it: 2 daily user standups."
        with mock.patch.object(time_entry_handler, "dependents", return_value=blocked):
            response = self.plan()
        assert response["errors"] == [{"index": 0, "field": "id", "messages": [message]}]
        assert not ChangeBatch.objects.exists()

        response = self.plan()
        assert response["ok"] is True, response
        with mock.patch.object(time_entry_handler, "dependents", return_value=blocked):
            response = self.query_check(APPLY, variables={"id": response["result"]["id"]})
        response = response["data"]["private"]["applyChangeBatch"]
        assert response["errors"] == [{"index": 0, "field": "id", "messages": [message]}]
        assert response["result"]["state"] == "FAILED"
        assert TimeEntry.objects.filter(pk=self.entry.pk).exists()
