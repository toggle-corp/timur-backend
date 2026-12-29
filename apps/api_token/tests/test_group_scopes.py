"""
Token scopes that need a permission work for the users and group members that hold it
"""

import datetime
import typing

from django.contrib.auth.models import Group

from apps.api_token.scopes import API_TOKEN_SCOPE_PERMISSIONS, ApiTokenScope
from apps.journal.factories import JournalFactory
from apps.journal.models import Journal
from apps.project.models import Deadline
from apps.track.factories import TimeEntryFactory
from apps.track.models import ChangeBatch, ChangeBatchItem
from apps.track.tests.test_calendar_and_quote_batches import CalendarAndQuoteTestCase
from apps.track.tests.test_change_batches import (
    APPLY,
    BATCH_RESULT,
    CHANGE_BATCH_DENIED,
    CHANGE_BATCH_ITEMS,
    CHANGE_BATCHES,
    DISCARD,
    user_with_perms,
)
from apps.user.factories import UserFactory, group_member
from apps.user.groups import HR, PROJECT_MANAGER, QUOTE_MANAGER

S = ApiTokenScope
Kind = ChangeBatch.Kind

TIME_ENTRY_DENIED = "Only users who can manage all time entries can access this"
TIME_ENTRY_READ_DENIED = "Only users who can view or manage all time entries can access this"

READS = {
    "timeEntries": "query { private { timeEntries { count } } }",
    "timeEntryAggregates": """
        query {
          private {
            timeEntryAggregates(dateGte: "2026-12-01", dateLte: "2026-12-31", groupBy: [USER]) { totalRows }
          }
        }
    """,
    "userAvailabilities": """
        query { private { userAvailabilities(dateGte: "2026-12-01", dateLte: "2026-12-31") { userId } } }
    """,
}


def plan_query(kind: str) -> str:
    return f"""
        mutation ($data: {kind}BatchPlanInput!) {{
          private {{
            plan{kind}Batch(data: $data) {{ {BATCH_RESULT} }}
          }}
        }}
    """


class GroupScopeTestCase(CalendarAndQuoteTestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        super().setUpTestData()
        cls.project_manager = group_member(PROJECT_MANAGER)
        cls.quote_manager_member = group_member(QUOTE_MANAGER)
        cls.outsider = UserFactory.create(is_staff=True)
        cls.time_entry_viewer = user_with_perms("view_all_time_entries")
        # HR members need no admin access, so no staff status
        cls.hr_member = UserFactory.create()
        cls.hr_member.groups.add(Group.objects.get(name=HR))

    @typing.override
    def setUp(self):
        super().setUp()
        self.time_entry = TimeEntryFactory.create(user=self.owner, task=self.task, date=datetime.date(2026, 12, 2))
        JournalFactory.create(user=self.owner, date=datetime.date(2026, 12, 3), leave_type=Journal.LeaveType.FULL)

    def request(self, user, scopes: list[ApiTokenScope], query: str, variables: dict | None = None) -> dict:
        return self.token_request(query, scopes, variables, user=user)

    def session_request(self, user, query: str, variables: dict | None = None) -> dict:
        self.client.force_login(user)
        response = self.client.post(
            "/graphql/",
            data={"query": query, "variables": variables},
            content_type="application/json",
        )
        self.client.logout()
        return response.json()

    def requests(self, user, scopes: list[ApiTokenScope], query: str, variables: dict | None = None) -> list[dict]:
        """
        The response by token with the scopes, then by session
        """
        return [self.request(user, scopes, query, variables), self.session_request(user, query, variables)]

    def write_cases(self) -> list[tuple[str, ApiTokenScope, dict, str]]:
        """
        Kind name, write scope, an update item, and the error of users without the permission
        """
        return [
            (
                "TimeEntry",
                S.TIME_ENTRY_WRITE,
                {"update": {"id": self.gID(self.time_entry.pk), "description": "Moved"}},
                TIME_ENTRY_DENIED,
            ),
            (
                "Task",
                S.TASK_WRITE,
                {"update": {"id": self.gID(self.task.pk), "name": "Renamed"}},
                "Only users who can manage tasks can access this",
            ),
            (
                "Contract",
                S.CONTRACT_WRITE,
                {"update": {"id": self.gID(self.contract_2.pk), "name": "Renamed"}},
                "Only users who can manage contracts can access this",
            ),
            (
                "Project",
                S.PROJECT_WRITE,
                {"update": {"id": self.gID(self.contract_2.project_id), "name": "Renamed"}},
                "Only users who can manage projects can access this",
            ),
            (
                "Deadline",
                S.DEADLINE_WRITE,
                {"update": {"id": self.gID(self.deadline.pk), "name": "Renamed"}},
                "Only users who can manage deadlines can access this",
            ),
            (
                "Event",
                S.EVENT_WRITE,
                {"update": {"id": self.gID(self.event.pk), "name": "Renamed"}},
                "Only users who can manage events can access this",
            ),
            (
                "Quote",
                S.QUOTE_WRITE,
                {"update": {"id": self.gID(self.quote.pk), "author": "Anonymous"}},
                "Only users who can manage quotes can access this",
            ),
        ]

    def plan(self, user, kind: str, scope: ApiTokenScope, item: dict) -> dict:
        return self.request(user, [scope], plan_query(kind), self.plan_data([item]))

    def plan_apply_and_discard(self, user, kind: str, scope: ApiTokenScope, item: dict):
        content = self.plan(user, kind, scope, item)
        assert "errors" not in content, (kind, content)
        response = content["data"]["private"][f"plan{kind}Batch"]
        batch = self.planned(response)
        with self.captureOnCommitCallbacks(execute=False):
            content = self.request(user, [scope], APPLY, {"id": self.gID(batch.pk)})
        assert content["data"]["private"]["applyChangeBatch"]["ok"] is True, (kind, content)
        batch = self.planned(self.plan(user, kind, scope, item)["data"]["private"][f"plan{kind}Batch"])
        content = self.request(user, [scope], DISCARD, {"id": self.gID(batch.pk)})
        assert content["data"]["private"]["discardChangeBatch"]["ok"] is True, (kind, content)


class TestReadScopes(GroupScopeTestCase):
    CASES = (
        (S.TIME_ENTRY_READ, "timeEntries"),
        (S.TIME_ENTRY_READ, "timeEntryAggregates"),
        (S.LEAVE_READ, "userAvailabilities"),
    )
    DENIED = {
        "timeEntries": TIME_ENTRY_DENIED,
        "timeEntryAggregates": TIME_ENTRY_READ_DENIED,
        "userAvailabilities": TIME_ENTRY_READ_DENIED,
    }

    def test_project_manager_passes(self):
        for scope, field in self.CASES:
            content = self.request(self.project_manager, [scope], READS[field])
            assert "errors" not in content, (field, content)
            assert content["data"]["private"][field] is not None, field

    def test_other_users_are_denied(self):
        for user in (self.quote_manager_member, self.outsider):
            for scope, field in self.CASES:
                content = self.request(user, [scope], READS[field])
                assert content["data"] is None, (field, content)
                assert self.error_messages(content) == {self.DENIED[field]}, field


class TestWriteScopes(GroupScopeTestCase):
    def test_project_manager_passes_every_kind(self):
        for kind, scope, item, _denied in self.write_cases():
            self.plan_apply_and_discard(self.project_manager, kind, scope, item)

    def test_quote_manager_passes_quotes_only(self):
        for kind, scope, item, denied in self.write_cases():
            if kind == "Quote":
                self.plan_apply_and_discard(self.quote_manager_member, kind, scope, item)
                continue
            content = self.plan(self.quote_manager_member, kind, scope, item)
            assert self.error_messages(content) == {denied}, kind

    def test_outsider_is_denied(self):
        for kind, scope, item, denied in self.write_cases():
            content = self.plan(self.outsider, kind, scope, item)
            assert content["data"] is None, (kind, content)
            assert self.error_messages(content) == {denied}, kind

    def test_outsider_cannot_apply_or_discard(self):
        content = self.plan(self.project_manager, "Task", S.TASK_WRITE, self.write_cases()[1][2])
        batch = self.planned(content["data"]["private"]["planTaskBatch"])
        for query in (APPLY, DISCARD):
            content = self.request(self.outsider, [S.TASK_WRITE], query, {"id": self.gID(batch.pk)})
            assert self.error_messages(content) == {CHANGE_BATCH_DENIED}

    def test_project_manager_moves_a_contract_with_its_deadlines(self):
        scopes = [S.CONTRACT_WRITE, S.DEADLINE_WRITE]
        item = {"update": {"id": self.gID(self.contract.pk), "project": self.gID(self.project_2.pk)}}
        content = self.request(self.project_manager, scopes, plan_query("Contract"), self.plan_data([item]))
        batch = self.planned(content["data"]["private"]["planContractBatch"])
        assert list(batch.items.order_by("index").values_list("kind", flat=True)) == [Kind.CONTRACT, Kind.DEADLINE]
        with self.captureOnCommitCallbacks(execute=False):
            content = self.request(self.project_manager, scopes, APPLY, {"id": self.gID(batch.pk)})
        assert content["data"]["private"]["applyChangeBatch"]["ok"] is True, content
        self.contract.refresh_from_db()
        self.deadline.refresh_from_db()
        assert self.contract.project == self.project_2
        assert self.deadline.project == self.project_2
        assert Deadline.objects.get(pk=self.deadline.pk).modified_by == self.project_manager


class TestChangeAuditScope(GroupScopeTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        # Batches of another user, one of each kind
        self.batches = {}
        for kind in Kind:
            batch = ChangeBatch.objects.create(
                kind=kind,
                actor=self.superuser,
                auth_method=ChangeBatch.AuthMethod.SESSION,
                reason="Audit",
            )
            ChangeBatchItem.objects.create(
                batch=batch,
                index=0,
                kind=kind,
                action=ChangeBatchItem.Action.UPDATE,
                target_id=1,
            )
            self.batches[kind] = batch

    def read(self, user) -> tuple[dict, dict]:
        return (
            self.request(user, [S.CHANGE_AUDIT_READ], CHANGE_BATCHES),
            self.request(user, [S.CHANGE_AUDIT_READ], CHANGE_BATCH_ITEMS),
        )

    def batch_ids(self, *kinds: int) -> list[str]:
        return sorted(str(self.gID(self.batches[kind].pk)) for kind in kinds)

    def test_project_manager_reads_every_kind(self):
        batches, items = self.read(self.project_manager)
        assert "errors" not in batches, batches
        assert "errors" not in items, items
        assert sorted(batch["id"] for batch in batches["data"]["private"]["changeBatches"]["items"]) == self.batch_ids(
            *Kind,
        )
        assert sorted(item["batchId"] for item in items["data"]["private"]["changeBatchItems"]["items"]) == (
            self.batch_ids(*Kind)
        )

    def test_quote_manager_reads_quote_batches(self):
        batches, items = self.read(self.quote_manager_member)
        assert [batch["id"] for batch in batches["data"]["private"]["changeBatches"]["items"]] == self.batch_ids(
            Kind.QUOTE,
        )
        assert [item["batchId"] for item in items["data"]["private"]["changeBatchItems"]["items"]] == self.batch_ids(
            Kind.QUOTE,
        )

    def test_outsider_is_denied(self):
        for content in self.read(self.outsider):
            assert content["data"] is None, content
            assert self.error_messages(content) == {CHANGE_BATCH_DENIED}


class TestTimeEntryViewer(GroupScopeTestCase):
    """
    The permission to view all time entries reads leave and time entry sums of every user, and nothing else
    """

    def viewers(self) -> list:
        return [self.time_entry_viewer, self.hr_member]

    def test_reads_sums_and_leave(self):
        for user in self.viewers():
            aggregates, aggregates_by_session = self.requests(user, [S.TIME_ENTRY_READ], READS["timeEntryAggregates"])
            leave, leave_by_session = self.requests(user, [S.LEAVE_READ], READS["userAvailabilities"])
            for content in (aggregates, aggregates_by_session):
                assert "errors" not in content, (user, content)
                assert content["data"]["private"]["timeEntryAggregates"] == {"totalRows": 1}
            for content in (leave, leave_by_session):
                assert "errors" not in content, (user, content)
                assert content["data"]["private"]["userAvailabilities"] == [{"userId": self.gID(self.owner.pk)}]

    def test_cannot_read_single_time_entries(self):
        for user in self.viewers():
            for content in self.requests(user, [S.TIME_ENTRY_READ, S.TIME_ENTRY_WRITE], READS["timeEntries"]):
                assert content["data"] is None, (user, content)
                assert self.error_messages(content) == {TIME_ENTRY_DENIED}

    def test_cannot_plan_batches(self):
        for user in self.viewers():
            for kind, scope, item, denied in self.write_cases():
                for content in self.requests(user, [scope], plan_query(kind), self.plan_data([item])):
                    assert content["data"] is None, (user, kind, content)
                    assert self.error_messages(content) == {denied}, kind

    def test_cannot_apply_or_discard(self):
        _kind, scope, item, _denied = self.write_cases()[0]
        content = self.plan(self.time_entry_manager, "TimeEntry", scope, item)
        batch = self.planned(content["data"]["private"]["planTimeEntryBatch"])
        for user in self.viewers():
            for query in (APPLY, DISCARD):
                for content in self.requests(user, [scope], query, {"id": self.gID(batch.pk)}):
                    assert content["data"] is None, (user, content)
                    assert self.error_messages(content) == {CHANGE_BATCH_DENIED}
        batch.refresh_from_db()
        assert batch.state == ChangeBatch.State.PLANNED
        self.time_entry.refresh_from_db()
        assert self.time_entry.description != "Moved"

    def test_cannot_read_change_batches(self):
        for user in self.viewers():
            for query in (CHANGE_BATCHES, CHANGE_BATCH_ITEMS):
                for content in self.requests(user, [S.CHANGE_AUDIT_READ], query):
                    assert content["data"] is None, (user, content)
                    assert self.error_messages(content) == {CHANGE_BATCH_DENIED}

    def test_usable_scopes(self):
        no_permission = {scope.name for scope in ApiTokenScope if scope not in API_TOKEN_SCOPE_PERMISSIONS}
        for user in self.viewers():
            content = self.session_request(user, "query { private { myUsableApiTokenScopes } }")
            assert set(content["data"]["private"]["myUsableApiTokenScopes"]) == no_permission | {
                "LEAVE_READ",
                "TIME_ENTRY_READ",
            }


class TestTimeEntryManager(GroupScopeTestCase):
    """
    The permission to manage all time entries alone reads and changes every user's time entries
    """

    def test_reads_everything(self):
        for scope, field in TestReadScopes.CASES:
            for content in self.requests(self.time_entry_manager, [scope], READS[field]):
                assert "errors" not in content, (field, content)
                assert content["data"]["private"][field] is not None, field

    def test_plans_applies_and_discards(self):
        kind, scope, item, _denied = self.write_cases()[0]
        self.plan_apply_and_discard(self.time_entry_manager, kind, scope, item)

    def test_usable_scopes(self):
        content = self.session_request(self.time_entry_manager, "query { private { myUsableApiTokenScopes } }")
        assert {"LEAVE_READ", "TIME_ENTRY_READ", "TIME_ENTRY_WRITE", "CHANGE_AUDIT_READ"} <= set(
            content["data"]["private"]["myUsableApiTokenScopes"],
        )
