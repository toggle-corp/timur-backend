import typing

from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.api_token.scopes import ApiTokenScope
from apps.api_token.tests.test_scopes import ScopeTestCase
from apps.track.change_batches.contract import contract_handler
from apps.track.factories import ContractFactory, TaskFactory
from apps.track.models import TimeEntry
from apps.user.factories import group_member
from apps.user.groups import HR, PROJECT_MANAGER

QUERY = """
    query ($date: Date!) {
      private { myTimeEntries(date: $date) { billing { isBillable durationAdjustment billedContractId } } }
    }
"""


class TestTimeEntryBilling(ScopeTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.billed = ContractFactory.create(
            project=self.task.contract.project,
            created_by=self.user,
            modified_by=self.user,
        )

    def billing(self, user) -> dict | None:
        TimeEntry.objects.filter(pk=self.time_entry.pk).update(
            user=user,
            duration=60,
            duration_adjustment=-15,
            is_billable=False,
            billed_contract=self.billed,
        )
        self.force_login(user)
        content = self.query_check(QUERY, variables={"date": self.date.isoformat()})
        return content["data"]["private"]["myTimeEntries"][0]["billing"]

    def test_only_managers_read_the_billing_of_time_entries(self):
        for group in (None, HR):
            user = group_member(group) if group else self.user
            assert self.billing(user) is None, group
        assert self.billing(group_member(PROJECT_MANAGER)) == {
            "isBillable": False,
            "durationAdjustment": -15,
            "billedContractId": self.gID(self.billed.pk),
        }

    def test_a_token_needs_the_scope_for_all_time_entries(self):
        variables = {"date": self.date.isoformat()}
        content = self.token_query(QUERY, [ApiTokenScope.MY_TIME_ENTRY_READ], variables)
        assert content["errors"][0]["message"] == "missing scope: time_entry:read"

    def test_one_permission_check_for_a_list_of_entries(self):
        manager = group_member(PROJECT_MANAGER)
        self.force_login(manager)
        entry = dict(user=manager, task=self.task, date=self.date, status=TimeEntry.Status.DONE)

        def query_count() -> int:
            with CaptureQueriesContext(connection) as queries:
                self.query_check(QUERY, variables={"date": self.date.isoformat()})
            return len(queries)

        TimeEntry.objects.create(client_id="1", **entry)
        one = query_count()
        TimeEntry.objects.bulk_create([TimeEntry(client_id=str(number), **entry) for number in range(2, 6)])
        assert query_count() == one

    def test_contract_with_time_entries_billed_to_it_is_kept(self):
        """An entry of the contract's own task that is also billed to it counts once"""
        own_task = TaskFactory.create(contract=self.billed, created_by=self.user, modified_by=self.user)
        TimeEntry.objects.filter(pk=self.time_entry.pk).update(billed_contract=self.billed)
        TimeEntry.objects.create(
            user=self.user,
            task=own_task,
            date=self.date,
            status=TimeEntry.Status.DONE,
            client_id="1",
            billed_contract=self.billed,
        )
        counts = {str(item) for item in contract_handler.dependents([self.billed.pk])[self.billed.pk]}
        assert counts == {"1 task", "2 time entries"}
