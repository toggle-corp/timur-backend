import datetime
import typing
from unittest import mock

from django.contrib.auth.models import Permission
from django.db import DataError, OperationalError, connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from ulid import ULID

from apps.api_token.factories import ApiTokenFactory
from apps.api_token.scopes import ApiTokenScope
from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.track.change_batches.base import logger as base_logger
from apps.track.change_batches.time_entry import time_entry_handler
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import ChangeBatch, ChangeBatchItem, Task, TimeEntry
from apps.user.factories import UserFactory
from main.tests import TestCase
from utils.network import parse_networks

S = ApiTokenScope
State = ChangeBatch.State
Action = ChangeBatchItem.Action

PLAN = """
    mutation ($data: TimeEntryBatchPlanInput!) {
      private {
        planTimeEntryBatch(data: $data) {
          ok
          errors {
            index
            field
            messages
          }
          result {
            id
            kind
            state
            reason
            clientLabel
            authMethod
            apiTokenId
            apiTokenName
            ipAddress
            actorId
            itemCount
            items {
              index
              action
              targetId
              userId
              before
              after
            }
          }
        }
      }
    }
"""

APPLY = """
    mutation ($id: ID!) {
      private {
        applyChangeBatch(id: $id) {
          ok
          errors {
            index
            field
            messages
          }
          result {
            id
            state
            appliedAt
            appliedAuthMethod
            appliedApiTokenId
            appliedApiTokenName
            appliedIp
            failure {
              index
              field
              messages
            }
            createdTargets {
              clientId
              id
            }
          }
        }
      }
    }
"""

DISCARD = """
    mutation ($id: ID!) {
      private {
        discardChangeBatch(id: $id) {
          ok
          errors {
            index
            field
            messages
          }
          result {
            id
            state
            items {
              index
              action
            }
          }
        }
      }
    }
"""

CHANGE_BATCHES = """
    query ($filters: ChangeBatchFilter) {
      private {
        changeBatches(filters: $filters) {
          count
          items {
            id
            state
            actorId
            itemCount
          }
        }
      }
    }
"""

CHANGE_BATCH_ITEMS = """
    query ($filters: ChangeBatchItemFilter, $order: ChangeBatchItemOrder, $pagination: OffsetPaginationInput) {
      private {
        changeBatchItems(filters: $filters, order: $order, pagination: $pagination) {
          count
          limit
          offset
          items {
            id
            batchId
            index
            action
            targetId
            userId
          }
        }
      }
    }
"""

PERMISSION_DENIED = "Only users who can manage all time entries can access this"
CHANGE_BATCH_PERMISSION_DENIED = (
    "Only users who can manage all time entries, tasks, contracts, projects, deadlines, events or quotes can access this"
)


def new_client_id() -> str:
    return str(ULID())


# The test client connects from 127.0.0.1; trusting it makes X-Forwarded-For name the client
TEST_CLIENT_PROXY = parse_networks(["127.0.0.1"], "TRUSTED_PROXY_NETWORKS")


class BatchTestCase(TestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.manager = UserFactory.create()
        cls.manager.user_permissions.add(Permission.objects.get(codename="manage_all_time_entries"))
        cls.other_manager = UserFactory.create()
        cls.other_manager.user_permissions.add(Permission.objects.get(codename="manage_all_time_entries"))
        cls.superuser = UserFactory.create(is_superuser=True)
        cls.user = UserFactory.create()
        cls.user_2 = UserFactory.create()
        ur_kwargs = dict(created_by=cls.manager, modified_by=cls.manager)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        contract = ContractFactory.create(project=project, **ur_kwargs)
        cls.task, cls.task_2 = TaskFactory.create_batch(2, contract=contract, **ur_kwargs)

    @typing.override
    def setUp(self):
        super().setUp()
        self.entry = TimeEntryFactory.create(
            user=self.user,
            task=self.task,
            date="2026-11-03",
            status=TimeEntry.Status.DONE,
            duration=60,
            description="Review",
            client_id=new_client_id(),
        )
        self.entry_to_delete = TimeEntryFactory.create(
            user=self.user_2,
            task=self.task,
            date="2026-11-04",
            status=TimeEntry.Status.DONE,
            duration=30,
            client_id=new_client_id(),
        )
        # Load the stored values (dates as date objects)
        self.entry.refresh_from_db()
        self.entry_to_delete.refresh_from_db()

    def create_item(self, user=None, **kwargs) -> dict:
        return {
            "create": {
                "user": self.gID((user or self.user).pk),
                "task": self.gID(self.task.pk),
                "date": "2026-11-05",
                "status": "DONE",
                "duration": 90,
                "clientId": new_client_id(),
                **kwargs,
            },
        }

    def plan_data(self, items: list[dict], **kwargs) -> dict:
        return {"data": {"reason": "Move November hours to the new task", "items": items, **kwargs}}

    def plan(self, items: list[dict], **kwargs) -> dict:
        content = self.query_check(PLAN, variables=self.plan_data(items, **kwargs))
        return content["data"]["private"]["planTimeEntryBatch"]

    def apply(self, batch_id) -> dict:
        return self.query_check(APPLY, variables={"id": self.gID(batch_id)})["data"]["private"]["applyChangeBatch"]

    def discard(self, batch_id) -> dict:
        return self.query_check(DISCARD, variables={"id": self.gID(batch_id)})["data"]["private"]["discardChangeBatch"]

    def plan_ok(self, items: list[dict] | None = None, **kwargs) -> ChangeBatch:
        response = self.plan(
            items
            or [
                self.create_item(),
                {"update": {"id": self.gID(self.entry.pk), "task": self.gID(self.task_2.pk), "duration": 45}},
                {"delete": {"id": self.gID(self.entry_to_delete.pk)}},
            ],
            **kwargs,
        )
        assert response["ok"] is True, response
        return ChangeBatch.objects.get(pk=response["result"]["id"])

    def token_request(self, query: str, scopes: list[ApiTokenScope], variables: dict | None = None, user=None) -> dict:
        token = ApiTokenFactory.create(user=user or self.manager, scopes=[scope.value for scope in scopes])
        response = self.client.post(
            "/graphql/",
            data={"query": query, "variables": variables},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token.secret}",
        )
        return response.json()

    @staticmethod
    def error_messages(content: dict) -> set[str]:
        return {error["message"] for error in content.get("errors", [])}


class TestBatchAccess(BatchTestCase):
    def test_session_without_permission_denied(self):
        self.force_login(self.user)
        for query, variables, message in [
            (PLAN, self.plan_data([self.create_item()]), PERMISSION_DENIED),
            (APPLY, {"id": "1"}, CHANGE_BATCH_PERMISSION_DENIED),
            (DISCARD, {"id": "1"}, CHANGE_BATCH_PERMISSION_DENIED),
            (CHANGE_BATCHES, {}, CHANGE_BATCH_PERMISSION_DENIED),
            (CHANGE_BATCH_ITEMS, {}, CHANGE_BATCH_PERMISSION_DENIED),
        ]:
            content = self.query_check(query, variables=variables, assert_errors=True)
            assert content["data"] is None
            assert self.error_messages(content) == {message}
        assert not ChangeBatch.objects.exists()

    def test_superuser_allowed(self):
        self.force_login(self.superuser)
        batch = self.plan_ok()
        assert batch.actor == self.superuser

    def test_token_without_scope_denied(self):
        for scopes in ([], [S.MY_TIME_ENTRY_WRITE], [S.TIME_ENTRY_READ, S.MY_TIME_ENTRY_READ]):
            content = self.token_request(PLAN, scopes, self.plan_data([self.create_item()]))
            assert self.error_messages(content) == {"missing scope: time_entry:write"}, (scopes, content)
            for query in (APPLY, DISCARD):
                content = self.token_request(query, scopes, {"id": "1"})
                assert self.error_messages(content) == {
                    "missing scope: one of contract:write, deadline:write, event:write, project:write, quote:write,"
                    " task:write, time_entry:write",
                }, (scopes, content)
        assert not ChangeBatch.objects.exists()

    def test_my_time_entry_write_token_cannot_read_all_or_plan(self):
        # The token's user can manage all time entries, so only the scope is missing
        scopes = [S.MY_TIME_ENTRY_WRITE]
        content = self.token_request("query { private { timeEntries { count items { id } } } }", scopes)
        assert content["data"] is None
        assert self.error_messages(content) == {"missing scope: time_entry:read"}, content
        content = self.token_request(PLAN, scopes, self.plan_data([self.create_item()]))
        assert self.error_messages(content) == {"missing scope: time_entry:write"}, content
        assert not ChangeBatch.objects.exists()

    def test_token_audit_needs_scope(self):
        for query in (CHANGE_BATCHES, CHANGE_BATCH_ITEMS):
            content = self.token_request(query, [S.TIME_ENTRY_WRITE])
            assert self.error_messages(content) == {"missing scope: change_audit:read"}, (query, content)
            content = self.token_request(query, [S.CHANGE_AUDIT_READ])
            assert "errors" not in content, (query, content)

    def test_token_user_without_permission_denied(self):
        content = self.token_request(
            PLAN,
            [S.TIME_ENTRY_WRITE, S.CHANGE_AUDIT_READ],
            self.plan_data([self.create_item()]),
            user=self.user,
        )
        assert self.error_messages(content) == {PERMISSION_DENIED}
        for query in (CHANGE_BATCHES, CHANGE_BATCH_ITEMS):
            content = self.token_request(query, [S.CHANGE_AUDIT_READ], user=self.user)
            assert self.error_messages(content) == {CHANGE_BATCH_PERMISSION_DENIED}, (query, content)
        assert not ChangeBatch.objects.exists()

    @override_settings(TRUSTED_PROXY_NETWORKS=TEST_CLIENT_PROXY)
    def test_token_plan_and_apply_record_provenance(self):
        token = ApiTokenFactory.create(user=self.manager, name="Reallocation script", scopes=[S.TIME_ENTRY_WRITE.value])
        authorization = f"Bearer {token.secret}"
        content = self.query_check(
            PLAN,
            variables=self.plan_data([self.create_item()]),
            HTTP_AUTHORIZATION=authorization,
            HTTP_X_FORWARDED_FOR="203.0.113.9",
        )
        result = content["data"]["private"]["planTimeEntryBatch"]["result"]
        assert result["authMethod"] == "API_TOKEN"
        assert result["apiTokenId"] == self.gID(token.pk)
        assert result["apiTokenName"] == "Reallocation script"
        assert result["ipAddress"] == "203.0.113.9"
        apply_token = ApiTokenFactory.create(
            user=self.manager,
            name="Apply script",
            scopes=[S.TIME_ENTRY_WRITE.value],
        )
        content = self.query_check(
            APPLY,
            variables={"id": result["id"]},
            HTTP_AUTHORIZATION=f"Bearer {apply_token.secret}",
            HTTP_X_FORWARDED_FOR="198.51.100.4",
        )
        applied = content["data"]["private"]["applyChangeBatch"]
        assert applied["ok"] is True, content
        assert applied["result"]["appliedAuthMethod"] == "API_TOKEN"
        assert applied["result"]["appliedApiTokenId"] == self.gID(apply_token.pk)
        assert applied["result"]["appliedApiTokenName"] == "Apply script"
        assert applied["result"]["appliedIp"] == "198.51.100.4"
        batch = ChangeBatch.objects.get(pk=result["id"])
        assert (
            batch.applied_auth_method,
            batch.applied_api_token,
            batch.applied_api_token_name,
            batch.applied_ip,
        ) == (
            ChangeBatch.AuthMethod.API_TOKEN,
            apply_token,
            "Apply script",
            "198.51.100.4",
        )
        # The plan-time provenance is kept
        assert (batch.auth_method, batch.api_token, batch.api_token_name, batch.ip_address) == (
            ChangeBatch.AuthMethod.API_TOKEN,
            token,
            "Reallocation script",
            "203.0.113.9",
        )
        # The token names outlive the tokens
        apply_token.delete()
        token.delete()
        batch.refresh_from_db()
        assert (batch.api_token, batch.api_token_name) == (None, "Reallocation script")
        assert (batch.applied_api_token, batch.applied_api_token_name) == (None, "Apply script")

    @override_settings(TRUSTED_PROXY_NETWORKS=TEST_CLIENT_PROXY)
    def test_token_failed_apply_records_provenance(self):
        self.force_login(self.manager)
        batch = self.plan_ok()
        TimeEntry.objects.filter(pk=self.entry.pk).update(description="Changed by the owner")
        token = ApiTokenFactory.create(user=self.manager, name="Failing script", scopes=[S.TIME_ENTRY_WRITE.value])
        self.client.logout()
        content = self.query_check(
            APPLY,
            variables={"id": self.gID(batch.pk)},
            HTTP_AUTHORIZATION=f"Bearer {token.secret}",
            HTTP_X_FORWARDED_FOR="198.51.100.7",
        )
        response = content["data"]["private"]["applyChangeBatch"]
        assert response["ok"] is False
        assert response["result"]["state"] == "FAILED"
        assert response["result"]["appliedAuthMethod"] == "API_TOKEN"
        assert response["result"]["appliedApiTokenId"] == self.gID(token.pk)
        assert response["result"]["appliedApiTokenName"] == "Failing script"
        assert response["result"]["appliedIp"] == "198.51.100.7"
        batch.refresh_from_db()
        assert batch.state == State.FAILED
        assert (
            batch.applied_auth_method,
            batch.applied_api_token,
            batch.applied_api_token_name,
            batch.applied_ip,
        ) == (
            ChangeBatch.AuthMethod.API_TOKEN,
            token,
            "Failing script",
            "198.51.100.7",
        )
        assert batch.applied_at is None
        token.delete()
        batch.refresh_from_db()
        assert (batch.applied_api_token, batch.applied_api_token_name) == (None, "Failing script")


class TestPlanBatch(BatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.manager)

    def test_plan_stores_before_and_after(self):
        create_item = self.create_item(description="Pairing", type="DEVELOPMENT", startTime="09:30:00")
        client_id = create_item["create"]["clientId"]
        entry_before = time_entry_handler.snapshot(self.entry)
        delete_before = time_entry_handler.full_snapshot(self.entry_to_delete)
        response = self.plan(
            [
                create_item,
                {"update": {"id": self.gID(self.entry.pk), "task": self.gID(self.task_2.pk), "duration": 45}},
                {"delete": {"id": self.gID(self.entry_to_delete.pk)}},
            ],
            clientLabel="claude script: nov-reallocation",
        )
        assert response["ok"] is True, response
        assert response["errors"] == []
        result = response["result"]
        assert result["kind"] == "TIME_ENTRY"
        assert result["state"] == "PLANNED"
        assert result["reason"] == "Move November hours to the new task"
        assert result["clientLabel"] == "claude script: nov-reallocation"
        assert result["authMethod"] == "SESSION"
        assert result["apiTokenId"] is None
        assert result["ipAddress"] == "127.0.0.1"
        assert result["actorId"] == self.gID(self.manager.pk)
        assert result["itemCount"] == 3
        assert result["items"] == [
            {
                "index": 0,
                "action": "CREATE",
                "targetId": None,
                "userId": self.gID(self.user.pk),
                "before": None,
                "after": {
                    "user": str(self.user.pk),
                    "task": str(self.task.pk),
                    "date": "2026-11-05",
                    "type": "DEVELOPMENT",
                    "status": "DONE",
                    "description": "Pairing",
                    "duration": 90,
                    "startTime": "09:30:00",
                    "clientId": client_id,
                    "durationAdjustment": None,
                    "isBillable": True,
                    "billedContract": None,
                },
            },
            {
                "index": 1,
                "action": "UPDATE",
                "targetId": self.gID(self.entry.pk),
                "userId": self.gID(self.user.pk),
                "before": entry_before,
                "after": {**entry_before, "task": str(self.task_2.pk), "duration": 45},
            },
            {
                "index": 2,
                "action": "DELETE",
                "targetId": self.gID(self.entry_to_delete.pk),
                "userId": self.gID(self.user_2.pk),
                "before": delete_before,
                "after": None,
            },
        ]
        # Planning writes no entry
        assert TimeEntry.objects.count() == 2
        self.entry.refresh_from_db()
        assert time_entry_handler.snapshot(self.entry) == entry_before

    def test_validation_errors_store_nothing(self):
        response = self.query_check(
            PLAN,
            variables=self.plan_data(
                [
                    self.create_item(),
                    self.create_item(task="999999"),
                    {"update": {"id": self.gID(self.entry.pk), "duration": -5}},
                    {"update": {"id": "999999", "duration": 5}},
                    {"delete": {"id": self.gID(self.entry.pk)}},
                ],
            ),
        )["data"]["private"]["planTimeEntryBatch"]
        assert response["ok"] is False
        assert response["result"] is None
        assert [(error["index"], error["field"]) for error in response["errors"]] == [
            (1, "task"),
            (2, "duration"),
            (3, "id"),
            (4, "id"),
        ]
        assert not ChangeBatch.objects.exists()
        assert not ChangeBatchItem.objects.exists()

    def test_owner_rules_apply(self):
        self.entry.duration_adjustment = 10
        self.entry.save()
        response = self.plan([{"update": {"id": self.gID(self.entry.pk), "duration": None}}])
        assert response["ok"] is False
        assert response["errors"] == [
            {
                "index": 0,
                "field": "nonFieldErrors",
                "messages": ["Duration needs to be defined before using Duration (Adjustment)"],
            },
        ]

    def test_batch_errors(self):
        response = self.plan([], reason="  ", clientLabel="x" * 256)
        assert response["ok"] is False
        assert [(error["index"], error["field"]) for error in response["errors"]] == [
            (None, "reason"),
            (None, "clientLabel"),
            (None, "items"),
        ]

    def test_at_most_1000_items(self):
        response = self.plan([{"delete": {"id": self.gID(self.entry.pk)}}] * 1001)
        assert response["ok"] is False
        assert response["errors"] == [
            {"index": None, "field": "items", "messages": ["A batch can have at most 1000 items."]},
        ]
        assert not ChangeBatch.objects.exists()

    def test_client_id_rules(self):
        duplicate = new_client_id()
        response = self.plan(
            [
                self.create_item(clientId="not-a-ulid"),
                self.create_item(clientId=self.entry.client_id),
                self.create_item(clientId=duplicate),
                self.create_item(clientId=duplicate),
                # The same client id for another user is fine
                self.create_item(user=self.user_2, clientId=duplicate),
                self.create_item(user=self.user_2, clientId=self.entry.client_id),
            ],
        )
        assert response["ok"] is False
        assert response["errors"] == [
            {"index": 0, "field": "clientId", "messages": ["Must be a ULID."]},
            {"index": 1, "field": "clientId", "messages": ["The user already has a time entry with this client id."]},
            {"index": 3, "field": "clientId", "messages": ["The user already has a time entry with this client id."]},
        ]
        assert not ChangeBatch.objects.exists()

    def test_user_and_client_id_cannot_change(self):
        content = self.query_check(
            PLAN,
            variables=self.plan_data(
                [{"update": {"id": self.gID(self.entry.pk), "user": self.gID(self.user_2.pk), "clientId": new_client_id()}}],
            ),
            assert_errors=True,
        )
        assert content["data"] is None
        assert not ChangeBatch.objects.exists()

    def test_item_needs_exactly_one_action(self):
        content = self.query_check(
            PLAN,
            variables=self.plan_data([{**self.create_item(), "delete": {"id": self.gID(self.entry.pk)}}]),
            assert_errors=True,
        )
        assert content["data"] is None
        assert not ChangeBatch.objects.exists()

    def test_plan_reports_invalid_ids_of_loaded_relations(self):
        response = self.plan(
            [
                self.create_item(),
                self.create_item(task="999999"),
                {**self.create_item(), "create": {**self.create_item()["create"], "user": "999999", "task": "abc"}},
            ],
        )
        assert response["ok"] is False
        assert [(error["index"], error["field"], error["messages"]) for error in response["errors"]] == [
            (1, "task", ['Invalid pk "999999" - object does not exist.']),
            (2, "user", ['Invalid pk "999999" - object does not exist.']),
            (2, "task", ["Incorrect type. Expected pk value, received str."]),
        ]

    def test_plan_queries_dont_grow_with_items(self):
        def plan_queries(count: int) -> int:
            items = [self.create_item(date=f"2026-11-{index % 28 + 1:02}") for index in range(count)]
            with CaptureQueriesContext(connection) as queries:
                self.plan_ok(items)
            return len(queries)

        few, many = plan_queries(10), plan_queries(ChangeBatch.MAX_ITEMS)
        # The users and tasks of the items are read once, not once per item
        assert few == many, (few, many)


class TestApplyBatch(BatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.manager)

    def test_apply(self):
        create_item = self.create_item()
        batch = self.plan_ok(
            [
                create_item,
                {"update": {"id": self.gID(self.entry.pk), "task": self.gID(self.task_2.pk), "duration": 45}},
                {"delete": {"id": self.gID(self.entry_to_delete.pk)}},
            ],
        )
        response = self.apply(batch.pk)
        assert response["ok"] is True, response
        assert response["result"]["state"] == "APPLIED"
        assert response["result"]["appliedAt"] is not None
        assert response["result"]["failure"] is None
        assert response["result"]["appliedAuthMethod"] == "SESSION"
        assert response["result"]["appliedApiTokenId"] is None
        assert response["result"]["appliedApiTokenName"] is None

        created = TimeEntry.objects.get(user=self.user, client_id=create_item["create"]["clientId"])
        assert response["result"]["createdTargets"] == [
            {"clientId": create_item["create"]["clientId"], "id": self.gID(created.pk)},
        ]
        assert (created.task, created.date, created.duration, created.status) == (
            self.task,
            datetime.date(2026, 11, 5),
            90,
            TimeEntry.Status.DONE,
        )
        self.entry.refresh_from_db()
        assert (self.entry.task, self.entry.duration, self.entry.description) == (self.task_2, 45, "Review")
        assert not TimeEntry.objects.filter(pk=self.entry_to_delete.pk).exists()

        batch.refresh_from_db()
        assert batch.state == State.APPLIED
        assert batch.items.get(index=0).target_id == created.pk
        # Deleted entries keep their id in the audit
        assert batch.items.get(index=2).target_id == self.entry_to_delete.pk

        # A batch is applied once
        response = self.apply(batch.pk)
        assert response["ok"] is False
        assert response["errors"][0]["messages"] == ["The batch is applied. Only a planned batch can be applied."]

    def test_billable_and_duration_adjustment(self):
        create_item = self.create_item(isBillable=False, durationAdjustment=-15)
        update = {"id": self.gID(self.entry.pk), "isBillable": False, "duration": 60, "durationAdjustment": 30}
        batch = self.plan_ok([create_item, {"update": update}])
        assert self.apply(batch.pk)["ok"] is True
        created = TimeEntry.objects.get(user=self.user, client_id=create_item["create"]["clientId"])
        self.entry.refresh_from_db()
        assert (created.is_billable, created.duration_adjustment) == (False, -15)
        assert (self.entry.is_billable, self.entry.duration_adjustment) == (False, 30)

        batch = self.plan_ok(
            [{"update": {"id": self.gID(self.entry.pk), "isBillable": True, "durationAdjustment": None}}],
        )
        assert self.apply(batch.pk)["ok"] is True
        self.entry.refresh_from_db()
        assert (self.entry.is_billable, self.entry.duration_adjustment) == (True, None)

        response = self.plan(
            [
                {"update": {"id": self.gID(self.entry.pk), "durationAdjustment": -61}},
                {"update": {"id": self.gID(self.entry_to_delete.pk), "isBillable": None}},
            ],
        )
        assert [(error["index"], error["field"]) for error in response["errors"]] == [
            (0, "nonFieldErrors"),
            (1, "isBillable"),
        ]
        response = self.plan([{"update": {"id": self.gID(self.entry.pk), "durationAdjustment": 40_000}}])
        assert [(error["index"], error["field"]) for error in response["errors"]] == [(0, "durationAdjustment")]

    def test_billed_contract(self):
        contract = self.gID(self.task_2.contract_id)
        create_item = self.create_item(billedContract=contract)
        batch = self.plan_ok(
            [create_item, {"update": {"id": self.gID(self.entry.pk), "billedContract": contract}}],
        )
        assert self.apply(batch.pk)["ok"] is True
        created = TimeEntry.objects.get(user=self.user, client_id=create_item["create"]["clientId"])
        self.entry.refresh_from_db()
        assert (created.billed_contract, self.entry.billed_contract) == (self.task_2.contract, self.task_2.contract)

        batch = self.plan_ok([{"update": {"id": self.gID(self.entry.pk), "billedContract": None}}])
        assert self.apply(batch.pk)["ok"] is True
        self.entry.refresh_from_db()
        assert self.entry.billed_contract is None

        response = self.plan([{"update": {"id": self.gID(self.entry.pk), "billedContract": "999999"}}])
        assert [(error["index"], error["field"]) for error in response["errors"]] == [(0, "billedContract")]

    def assert_failed_and_unchanged(self, batch: ChangeBatch, response: dict, expected_errors: list[dict]):
        assert response["ok"] is False
        assert response["errors"] == expected_errors
        assert response["result"]["state"] == "FAILED"
        assert response["result"]["failure"] == expected_errors
        batch.refresh_from_db()
        assert batch.state == State.FAILED
        assert batch.failure == expected_errors
        assert batch.applied_at is None
        # Nothing is written: no created entry, no update, no delete
        assert TimeEntry.objects.count() == 2
        assert TimeEntry.objects.filter(pk=self.entry_to_delete.pk).exists()
        assert not batch.items.filter(target_id__isnull=False, action=Action.CREATE).exists()

    def test_targets_locked_in_id_order(self):
        batch = self.plan_ok()
        with CaptureQueriesContext(connection) as queries:
            assert self.apply(batch.pk)["ok"] is True
        entry_ids = ", ".join(str(pk) for pk in sorted((self.entry.pk, self.entry_to_delete.pk)))
        # Applies that lock some of the same entries lock them in the same order, so they can't deadlock
        assert any(
            query["sql"].startswith('SELECT "track_timeentry"."id"')
            and query["sql"].endswith(
                f'WHERE "track_timeentry"."id" IN ({entry_ids}) ORDER BY "track_timeentry"."id" ASC FOR UPDATE',
            )
            for query in queries.captured_queries
        ), [query["sql"] for query in queries.captured_queries]

    def test_concurrent_failure_fails_batch(self):
        batch = self.plan_ok()
        write = time_entry_handler.write

        def write_then_deadlock(*args):
            write(*args)
            raise OperationalError("deadlock detected")

        with mock.patch.object(time_entry_handler, "write", side_effect=write_then_deadlock):
            response = self.apply(batch.pk)
        self.assert_failed_and_unchanged(
            batch,
            response,
            [
                {
                    "index": None,
                    "field": "nonFieldErrors",
                    "messages": ["The batch could not be applied because of a concurrent change. Plan a new batch."],
                },
            ],
        )
        self.entry.refresh_from_db()
        assert (self.entry.task, self.entry.duration) == (self.task, 60)

    def test_unexpected_database_error_fails_batch(self):
        batch = self.plan_ok()
        write = time_entry_handler.write

        def write_then_fail(*args):
            write(*args)
            with connection.cursor() as cursor:
                # Division by zero raises a DataError
                cursor.execute("SELECT 1 / 0")

        with (
            mock.patch.object(time_entry_handler, "write", side_effect=write_then_fail),
            self.assertLogs(base_logger, level="ERROR") as logs,
        ):
            response = self.apply(batch.pk)
        self.assert_failed_and_unchanged(
            batch,
            response,
            [
                {
                    "index": None,
                    "field": "nonFieldErrors",
                    "messages": ["The batch could not be applied because of an unexpected error. Plan a new batch."],
                },
            ],
        )
        assert logs.records[-1].getMessage() == f"Change batch {batch.pk} failed to apply because of an unexpected error"
        exc_info = logs.records[-1].exc_info
        assert exc_info is not None
        assert isinstance(exc_info[1], DataError)

    def test_entry_changed_after_planning(self):
        batch = self.plan_ok()
        TimeEntry.objects.filter(pk=self.entry.pk).update(description="Changed by the owner")
        response = self.apply(batch.pk)
        self.assert_failed_and_unchanged(
            batch,
            response,
            [{"index": 1, "field": "id", "messages": ["The time entry changed after the batch was planned."]}],
        )
        self.entry.refresh_from_db()
        assert (self.entry.task, self.entry.duration) == (self.task, 60)

    def test_entry_deleted_after_planning(self):
        batch = self.plan_ok()
        self.entry.delete()
        response = self.apply(batch.pk)
        assert response["ok"] is False
        assert response["errors"] == [
            {"index": 1, "field": "id", "messages": ["The time entry was deleted after the batch was planned."]},
        ]
        assert TimeEntry.objects.filter(pk=self.entry_to_delete.pk).exists()
        batch.refresh_from_db()
        assert batch.state == State.FAILED

    def test_tasks_locked_in_id_order(self):
        batch = self.plan_ok()
        with CaptureQueriesContext(connection) as queries:
            assert self.apply(batch.pk)["ok"] is True
        task_ids = ", ".join(str(pk) for pk in sorted((self.task.pk, self.task_2.pk)))
        # A concurrent delete or archive of these tasks waits for the apply
        assert any(
            query["sql"].startswith('SELECT "track_task"."id" FROM "track_task"')
            and query["sql"].endswith(
                f'WHERE "track_task"."id" IN ({task_ids}) ORDER BY "track_task"."id" ASC FOR NO KEY UPDATE',
            )
            for query in queries.captured_queries
        ), [query["sql"] for query in queries.captured_queries]

    def test_task_deleted_after_planning(self):
        task = TaskFactory.create(contract=self.task.contract, created_by=self.manager, modified_by=self.manager)
        batch = self.plan_ok([self.create_item(task=self.gID(task.pk))])
        task_id = task.pk
        task.delete()
        response = self.apply(batch.pk)
        assert response["ok"] is False
        assert response["errors"] == [
            {"index": 0, "field": "task", "messages": [f'Invalid pk "{task_id}" - object does not exist.']},
        ]
        batch.refresh_from_db()
        assert batch.state == State.FAILED
        assert TimeEntry.objects.count() == 2

    def test_task_deleted_during_apply(self):
        task = TaskFactory.create(contract=self.task.contract, created_by=self.manager, modified_by=self.manager)
        batch = self.plan_ok([self.create_item(task=self.gID(task.pk))])
        write = time_entry_handler.write

        def delete_task_then_write(*args):
            # A concurrent transaction deletes the task after the apply's checks
            Task.objects.filter(pk=task.pk).delete()
            write(*args)

        with mock.patch.object(time_entry_handler, "write", side_effect=delete_task_then_write):
            response = self.apply(batch.pk)
        expected = [
            {
                "index": None,
                "field": "nonFieldErrors",
                "messages": [
                    "The batch could not be applied because a concurrent change removed or changed a record it"
                    " references. Plan a new batch.",
                ],
            },
        ]
        assert response["errors"] == expected
        batch.refresh_from_db()
        assert (batch.state, batch.failure) == (State.FAILED, expected)
        assert TimeEntry.objects.count() == 2
        # The failed apply rolled back its writes, the task delete included
        assert Task.objects.filter(pk=task.pk).exists()

    def test_client_id_used_after_planning(self):
        create_item = self.create_item()
        batch = self.plan_ok([create_item, {"delete": {"id": self.gID(self.entry_to_delete.pk)}}])
        TimeEntryFactory.create(
            user=self.user,
            task=self.task,
            date="2026-11-05",
            client_id=create_item["create"]["clientId"],
        )
        response = self.apply(batch.pk)
        assert response["ok"] is False
        assert response["errors"] == [
            {"index": 0, "field": "clientId", "messages": ["The user already has a time entry with this client id."]},
        ]
        assert TimeEntry.objects.filter(pk=self.entry_to_delete.pk).exists()
        batch.refresh_from_db()
        assert batch.state == State.FAILED

    def test_client_id_used_by_other_batch(self):
        create_item = self.create_item()
        batch = self.plan_ok([create_item])
        other_batch = self.plan_ok([create_item])
        with CaptureQueriesContext(connection) as queries:
            assert self.apply(batch.pk)["ok"] is True
        # The users of created entries are locked, so concurrent applies check their client ids one at a time
        assert any(
            query["sql"].startswith('SELECT "user_user"."id" FROM "user_user"') and query["sql"].endswith("FOR UPDATE")
            for query in queries.captured_queries
        )
        response = self.apply(other_batch.pk)
        assert response["ok"] is False
        assert response["errors"] == [
            {"index": 0, "field": "clientId", "messages": ["The user already has a time entry with this client id."]},
        ]
        other_batch.refresh_from_db()
        assert other_batch.state == State.FAILED
        assert TimeEntry.objects.filter(user=self.user, client_id=create_item["create"]["clientId"]).count() == 1

    def test_only_creator_can_apply(self):
        batch = self.plan_ok()
        # Another user's batch is not found, as if it didn't exist
        for user in (self.other_manager, self.superuser):
            self.force_login(user)
            response = self.apply(batch.pk)
            assert response == {
                "ok": False,
                "errors": [{"index": None, "field": "nonFieldErrors", "messages": ["Batch not found."]}],
                "result": None,
            }
        batch.refresh_from_db()
        assert batch.state == State.PLANNED
        assert TimeEntry.objects.count() == 2

    def test_unknown_batch(self):
        for batch_id in ("999999", "abc"):
            response = self.query_check(APPLY, variables={"id": batch_id})["data"]["private"]["applyChangeBatch"]
            assert response["errors"][0]["messages"] == ["Batch not found."]

    def test_expired_batch(self):
        batch = self.plan_ok()
        ChangeBatch.objects.filter(pk=batch.pk).update(
            created_at=timezone.now() - datetime.timedelta(hours=24, seconds=1),
        )

        # Read API shows the batch as expired before anyone applies it
        content = self.query_check(CHANGE_BATCHES, variables={"filters": {"states": ["EXPIRED"]}})
        assert [item["state"] for item in content["data"]["private"]["changeBatches"]["items"]] == ["EXPIRED"]
        content = self.query_check(CHANGE_BATCHES, variables={"filters": {"states": ["PLANNED"]}})
        assert content["data"]["private"]["changeBatches"]["count"] == 0

        response = self.apply(batch.pk)
        assert response["ok"] is False
        assert response["errors"][0]["messages"] == ["The batch is expired. Only a planned batch can be applied."]
        assert response["result"]["state"] == "EXPIRED"
        batch.refresh_from_db()
        assert batch.state == State.EXPIRED
        assert TimeEntry.objects.count() == 2
        self.entry.refresh_from_db()
        assert self.entry.task == self.task

    def test_not_expired_within_24_hours(self):
        batch = self.plan_ok()
        ChangeBatch.objects.filter(pk=batch.pk).update(created_at=timezone.now() - datetime.timedelta(hours=23))
        assert self.apply(batch.pk)["ok"] is True


class TestDiscardBatch(BatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.manager)

    def test_discard(self):
        batch = self.plan_ok()
        response = self.discard(batch.pk)
        assert response["ok"] is True, response
        assert response["result"]["state"] == "DISCARDED"
        assert response["result"]["items"] == [
            {"index": 0, "action": "CREATE"},
            {"index": 1, "action": "UPDATE"},
            {"index": 2, "action": "DELETE"},
        ]
        batch.refresh_from_db()
        assert batch.state == State.DISCARDED
        assert batch.items.count() == 3
        assert (
            batch.applied_auth_method,
            batch.applied_api_token,
            batch.applied_api_token_name,
            batch.applied_ip,
        ) == (None, None, "", None)

        response = self.apply(batch.pk)
        assert response["ok"] is False
        assert response["errors"][0]["messages"] == ["The batch is discarded. Only a planned batch can be applied."]
        assert TimeEntry.objects.count() == 2

    def test_only_creator_can_discard(self):
        batch = self.plan_ok()
        self.force_login(self.other_manager)
        response = self.discard(batch.pk)
        assert response["ok"] is False
        assert response["result"] is None
        assert response["errors"][0]["messages"] == ["Batch not found."]
        batch.refresh_from_db()
        assert batch.state == State.PLANNED


class TestChangeBatchesQuery(BatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.manager)
        self.manager_batch = self.plan_ok([self.create_item()])
        self.force_login(self.other_manager)
        self.other_batch = self.plan_ok([self.create_item(user=self.user_2)])
        self.discard(self.other_batch.pk)

    def batch_ids(self, filters: dict | None = None) -> list[str | None]:
        content = self.query_check(CHANGE_BATCHES, variables={"filters": filters or {}})
        return [item["id"] for item in content["data"]["private"]["changeBatches"]["items"]]

    def test_superusers_and_managers_see_every_batch(self):
        for user in (self.manager, self.other_manager, self.superuser):
            self.force_login(user)
            assert self.batch_ids() == [self.gID(self.other_batch.pk), self.gID(self.manager_batch.pk)]

    def test_item_count(self):
        self.force_login(self.manager)
        self.plan_ok()
        content = self.query_check(CHANGE_BATCHES, variables={"filters": {}})
        assert [item["itemCount"] for item in content["data"]["private"]["changeBatches"]["items"]] == [3, 1, 1]
        # One query counts the items of every batch of the page
        with CaptureQueriesContext(connection) as queries:
            self.query_check(CHANGE_BATCHES, variables={"filters": {}})
        assert sum('"track_changebatchitem"' in query["sql"] for query in queries.captured_queries) == 1

    def test_filters(self):
        self.force_login(self.manager)
        manager_batch, other_batch = self.gID(self.manager_batch.pk), self.gID(self.other_batch.pk)
        assert self.batch_ids({"actors": [self.gID(self.manager.pk)]}) == [manager_batch]
        assert self.batch_ids({"affectedUsers": [self.gID(self.user_2.pk)]}) == [other_batch]
        assert self.batch_ids({"affectedUsers": [self.gID(self.user.pk), self.gID(self.user_2.pk)]}) == [
            other_batch,
            manager_batch,
        ]
        assert self.batch_ids({"states": ["DISCARDED"]}) == [other_batch]
        assert self.batch_ids({"kind": "TIME_ENTRY"}) == [other_batch, manager_batch]
        assert self.batch_ids({"kind": "TASK"}) == []
        assert self.batch_ids({"states": ["PLANNED", "DISCARDED"]}) == [other_batch, manager_batch]
        ChangeBatch.objects.filter(pk=self.manager_batch.pk).update(
            created_at=timezone.now() - datetime.timedelta(days=3),
        )
        yesterday = (timezone.now() - datetime.timedelta(days=1)).isoformat()
        assert self.batch_ids({"createdAt": {"gte": yesterday}}) == [other_batch]
        assert self.batch_ids({"createdAt": {"range": {"start": "2020-01-01T00:00:00Z", "end": yesterday}}}) == [
            manager_batch,
        ]


class TestChangeBatchItemsQuery(BatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.manager)
        self.batch = self.plan_ok()
        self.force_login(self.other_manager)
        self.other_batch = self.plan_ok([self.create_item(user=self.user_2)])
        self.items = list(self.batch.items.order_by("index"))
        self.other_item = self.other_batch.items.get()

    def item_list(self, filters: dict | None = None, order: dict | None = None, pagination: dict | None = None) -> dict:
        content = self.query_check(
            CHANGE_BATCH_ITEMS,
            variables={"filters": filters, "order": order, "pagination": pagination},
        )
        return content["data"]["private"]["changeBatchItems"]

    def item_ids(self, filters: dict | None = None) -> list[str | None]:
        return [item["id"] for item in self.item_list(filters)["items"]]

    def gIDs(self, *items: ChangeBatchItem) -> list[str | None]:
        return [self.gID(item.pk) for item in items]

    def test_superusers_and_managers_see_every_item(self):
        newest_first = self.gIDs(self.other_item, *self.items[::-1])
        for user in (self.manager, self.other_manager, self.superuser):
            self.force_login(user)
            assert self.item_ids() == newest_first

    def test_fields(self):
        assert self.item_list({"batch": self.gID(self.other_batch.pk)})["items"] == [
            {
                "id": self.gID(self.other_item.pk),
                "batchId": self.gID(self.other_batch.pk),
                "index": 0,
                "action": "CREATE",
                "targetId": None,
                "userId": self.gID(self.user_2.pk),
            },
        ]

    def test_filters(self):
        create, update, delete = self.items
        assert self.item_ids({"batch": self.gID(self.batch.pk)}) == self.gIDs(delete, update, create)
        assert self.item_ids({"user": self.gID(self.user_2.pk)}) == self.gIDs(self.other_item, delete)
        assert self.item_ids({"action": "CREATE"}) == self.gIDs(self.other_item, create)
        assert self.item_ids({"targetId": self.gID(self.entry.pk)}) == self.gIDs(update)
        assert self.item_ids({"batch": self.gID(self.batch.pk), "user": self.gID(self.user_2.pk)}) == self.gIDs(delete)
        assert self.item_ids({"batch": self.gID(self.other_batch.pk), "action": "DELETE"}) == []

    def test_order_and_pagination(self):
        all_ids = self.gIDs(*self.items, self.other_item)
        pages = [self.item_list(order={"id": "ASC"}, pagination={"offset": offset, "limit": 3}) for offset in (0, 3)]
        assert [(page["count"], page["limit"], page["offset"]) for page in pages] == [(4, 3, 0), (4, 3, 3)]
        assert [item["id"] for page in pages for item in page["items"]] == all_ids
        # The count is of the filtered items, before paging
        page = self.item_list({"batch": self.gID(self.batch.pk)}, {"id": "ASC"}, {"offset": 1, "limit": 1})
        assert (page["count"], [item["id"] for item in page["items"]]) == (3, self.gIDs(self.items[1]))


class TestStartTimeWithOffset(BatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.manager)

    def test_after_matches_the_stored_row(self):
        """
        The column has no time zone: the row keeps the time as sent, without the offset
        """
        batch = self.plan_ok(
            [
                self.create_item(startTime="10:00:00+05:45"),
                {"update": {"id": self.gID(self.entry.pk), "startTime": "23:30:00-02:00"}},
            ],
        )
        assert [item.after["startTime"] for item in batch.items.order_by("index")] == ["10:00:00", "23:30:00"]
        response = self.apply(batch.pk)
        assert response["ok"] is True, response
        for item in batch.items.all():
            row = TimeEntry.objects.get(pk=item.target_id)
            assert item.after == time_entry_handler.snapshot(row)
