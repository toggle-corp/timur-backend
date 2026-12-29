import typing
from unittest import mock

from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from ulid import ULID

from apps.api_token.factories import ApiTokenFactory
from apps.api_token.scopes import ApiTokenScope
from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.project.models import Project, ProjectRepository
from apps.track.change_batches.contract import contract_handler
from apps.track.change_batches.task import task_handler
from apps.track.factories import ContractFactory, TaskFactory
from apps.track.models import ChangeBatch, ChangeBatchItem, Contract, Task
from apps.user.factories import UserFactory
from main.tests import TestCase

S = ApiTokenScope
State = ChangeBatch.State
Kind = ChangeBatch.Kind

BATCH_RESULT = """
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
      itemCount
      failure {
        index
        field
        messages
      }
      items {
        index
        action
        targetId
        userId
        before
        after
      }
      createdTargets {
        clientId
        id
      }
    }
"""

PLAN_TASK = f"""
    mutation ($data: TaskBatchPlanInput!) {{
      private {{
        planTaskBatch(data: $data) {{ {BATCH_RESULT} }}
      }}
    }}
"""

PLAN_CONTRACT = f"""
    mutation ($data: ContractBatchPlanInput!) {{
      private {{
        planContractBatch(data: $data) {{ {BATCH_RESULT} }}
      }}
    }}
"""

PLAN_TIME_ENTRY = """
    mutation ($data: TimeEntryBatchPlanInput!) {
      private {
        planTimeEntryBatch(data: $data) { ok }
      }
    }
"""

APPLY = f"""
    mutation ($id: ID!) {{
      private {{
        applyChangeBatch(id: $id) {{ {BATCH_RESULT} }}
      }}
    }}
"""

DISCARD = f"""
    mutation ($id: ID!) {{
      private {{
        discardChangeBatch(id: $id) {{ {BATCH_RESULT} }}
      }}
    }}
"""

CHANGE_BATCHES = """
    query ($filters: ChangeBatchFilter) {
      private {
        changeBatches(filters: $filters) {
          count
          items {
            id
            kind
          }
        }
      }
    }
"""

CHANGE_BATCH_ITEMS = """
    query ($filters: ChangeBatchItemFilter) {
      private {
        changeBatchItems(filters: $filters) {
          count
          items {
            id
            batchId
            targetId
            action
          }
        }
      }
    }
"""

TIME_ENTRY_DENIED = "Only users who can manage all time entries can access this"
TASK_DENIED = "Only users who can manage tasks can access this"
CONTRACT_DENIED = "Only users who can manage contracts can access this"
CHANGE_BATCH_DENIED = (
    "Only users who can manage all time entries, tasks, contracts, projects, deadlines, events or quotes can access this"
)
BATCH_NOT_FOUND = [{"index": None, "field": "nonFieldErrors", "messages": ["Batch not found."]}]


def new_client_id() -> str:
    return str(ULID())


def user_with_perms(*codenames: str):
    user = UserFactory.create()
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return user


class ChangeBatchTestCase(TestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.task_manager = user_with_perms("manage_tasks")
        cls.contract_manager = user_with_perms("manage_contracts")
        cls.time_entry_manager = user_with_perms("manage_all_time_entries")
        cls.superuser = UserFactory.create(is_superuser=True)
        cls.user = UserFactory.create()
        cls.owner = UserFactory.create()
        cls.ur_kwargs = dict(created_by=cls.owner, modified_by=cls.owner)
        client = ClientFactory.create(**cls.ur_kwargs)
        contractor = ContractorFactory.create(**cls.ur_kwargs)
        cls.project, cls.project_2 = ProjectFactory.create_batch(
            2,
            project_client=client,
            contractor=contractor,
            **cls.ur_kwargs,
        )
        cls.archived_project = ProjectFactory.create(
            project_client=client,
            contractor=contractor,
            is_archived=True,
            **cls.ur_kwargs,
        )

    @typing.override
    def setUp(self):
        super().setUp()
        self.contract, self.contract_2 = ContractFactory.create_batch(2, project=self.project, **self.ur_kwargs)
        self.archived_contract = ContractFactory.create(project=self.project, is_archived=True, **self.ur_kwargs)
        self.task, self.task_2 = TaskFactory.create_batch(2, contract=self.contract, estimated_hours=10, **self.ur_kwargs)
        self.archived_task = TaskFactory.create(contract=self.contract, is_archived=True, **self.ur_kwargs)

    def plan_data(self, items: list[dict], **kwargs) -> dict:
        return {"data": {"reason": "Reorganize the support contracts", "items": items, **kwargs}}

    def run_mutation(self, query: str, name: str, variables: dict) -> dict:
        return self.query_check(query, variables=variables)["data"]["private"][name]

    def plan_task(self, items: list[dict], **kwargs) -> dict:
        return self.run_mutation(PLAN_TASK, "planTaskBatch", self.plan_data(items, **kwargs))

    def plan_contract(self, items: list[dict], **kwargs) -> dict:
        return self.run_mutation(PLAN_CONTRACT, "planContractBatch", self.plan_data(items, **kwargs))

    def apply(self, batch_id) -> dict:
        return self.run_mutation(APPLY, "applyChangeBatch", {"id": self.gID(batch_id)})

    def discard(self, batch_id) -> dict:
        return self.run_mutation(DISCARD, "discardChangeBatch", {"id": self.gID(batch_id)})

    def planned(self, response: dict) -> ChangeBatch:
        assert response["ok"] is True, response
        return ChangeBatch.objects.get(pk=response["result"]["id"])

    def create_task_item(self, **kwargs) -> dict:
        return {
            "create": {"name": "Code review", "contract": self.gID(self.contract.pk), "clientId": new_client_id(), **kwargs},
        }

    def create_contract_item(self, **kwargs) -> dict:
        return {
            "create": {"name": "Support 2027", "project": self.gID(self.project.pk), "clientId": new_client_id(), **kwargs},
        }

    @staticmethod
    def target(instance) -> dict:
        return {"id": str(instance.pk)}

    @staticmethod
    def errors(response: dict) -> list[tuple]:
        return [(error["index"], error["field"], error["messages"]) for error in response["errors"]]

    @staticmethod
    def error_messages(content: dict) -> set[str]:
        return {error["message"] for error in content.get("errors", [])}

    def token_request(self, query: str, scopes: list[ApiTokenScope], variables: dict | None = None, user=None) -> dict:
        token = ApiTokenFactory.create(user=user, scopes=[scope.value for scope in scopes])
        response = self.client.post(
            "/graphql/",
            data={"query": query, "variables": variables},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token.secret}",
        )
        return response.json()


class TestTaskBatch(ChangeBatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.task_manager)

    def test_plan_stores_before_and_after(self):
        create_item = self.create_task_item(estimatedHours=4.5)
        client_id = create_item["create"]["clientId"]
        task_before = task_handler.snapshot(self.task)
        response = self.plan_task(
            [
                create_item,
                {"update": {"id": self.gID(self.task.pk), "name": "Renamed", "contract": self.gID(self.contract_2.pk)}},
                {"archive": self.target(self.task_2)},
                {"unarchive": self.target(self.archived_task)},
            ],
            clientLabel="script: reorganize",
        )
        assert response["ok"] is True, response
        result = response["result"]
        assert (result["kind"], result["state"], result["itemCount"]) == ("TASK", "PLANNED", 4)
        assert result["items"] == [
            {
                "index": 0,
                "action": "CREATE",
                "targetId": None,
                "userId": None,
                "before": None,
                "after": {
                    "name": "Code review",
                    "contract": str(self.contract.pk),
                    "estimatedHours": 4.5,
                    "epicCode": None,
                    "repository": None,
                    "isArchived": False,
                    "clientId": client_id,
                },
            },
            {
                "index": 1,
                "action": "UPDATE",
                "targetId": self.gID(self.task.pk),
                "userId": None,
                "before": task_before,
                "after": {**task_before, "name": "Renamed", "contract": str(self.contract_2.pk)},
            },
            {
                "index": 2,
                "action": "ARCHIVE",
                "targetId": self.gID(self.task_2.pk),
                "userId": None,
                "before": task_handler.snapshot(self.task_2),
                "after": {**task_handler.snapshot(self.task_2), "isArchived": True},
            },
            {
                "index": 3,
                "action": "UNARCHIVE",
                "targetId": self.gID(self.archived_task.pk),
                "userId": None,
                "before": task_handler.snapshot(self.archived_task),
                "after": {**task_handler.snapshot(self.archived_task), "isArchived": False},
            },
        ]
        # Planning writes nothing
        assert Task.objects.count() == 3
        self.task.refresh_from_db()
        assert task_handler.snapshot(self.task) == task_before

    def test_validation_errors_store_nothing(self):
        response = self.plan_task(
            [
                self.create_task_item(),
                self.create_task_item(name=""),
                self.create_task_item(contract="999999"),
                {"update": {"id": "999999", "name": "Missing"}},
                {"update": {"id": self.gID(self.task.pk), "contract": "999999"}},
                {"archive": self.target(self.task)},
            ],
        )
        assert response["ok"] is False
        assert response["result"] is None
        assert [(error["index"], error["field"]) for error in response["errors"]] == [
            (1, "name"),
            (2, "contract"),
            (3, "id"),
            (4, "contract"),
            (5, "id"),
        ]
        assert response["errors"][2]["messages"] == ["Task not found."]
        assert response["errors"][4]["messages"] == ["The task is already changed by another item of this batch."]
        assert not ChangeBatch.objects.exists()
        assert not ChangeBatchItem.objects.exists()

    def test_repository_of_a_task_that_moves(self):
        """
        A task keeps its repository in the same project, and loses it in another project. The diff shows it
        """
        repository = ProjectRepository.objects.create(
            project=self.project,
            url="https://github.com/org/api",
            **self.ur_kwargs,
        )
        Task.objects.filter(pk=self.task.pk).update(repository=repository)
        other_contract = ContractFactory.create(project=self.project_2, **self.ur_kwargs)
        for contract, expected in ((self.contract_2, repository), (other_contract, None)):
            update = {"id": self.gID(self.task.pk), "contract": self.gID(contract.pk)}
            batch = self.planned(self.plan_task([{"update": update}]))
            item = batch.items.get()
            assert item.before["repository"] == str(repository.pk)
            assert item.after["repository"] == (str(expected.pk) if expected else None)
            assert self.apply(batch.pk)["ok"] is True
            self.task.refresh_from_db()
            assert (self.task.contract, self.task.repository) == (contract, expected)

    def test_batch_planned_before_a_field_existed(self):
        batch = self.planned(self.plan_task([{"update": {"id": self.gID(self.task.pk), "name": "Renamed"}}]))
        item = batch.items.get()
        for values in (item.before, item.after):
            del values["epicCode"]
        item.save()
        assert self.errors(self.apply(batch.pk)) == [(0, "id", ["The task changed after the batch was planned."])]

    def test_epic_code(self):
        """
        A batch sets, changes and clears the epic code. A move to another contract keeps it
        """
        Task.objects.filter(pk=self.task_2.pk).update(epic_code="E02")
        create_item = self.create_task_item(epicCode="E05")
        batch = self.planned(
            self.plan_task(
                [
                    create_item,
                    {"update": {"id": self.gID(self.task.pk), "epicCode": "E05", "contract": self.gID(self.contract_2.pk)}},
                    {"update": {"id": self.gID(self.task_2.pk), "epicCode": None}},
                ],
            ),
        )
        response = self.apply(batch.pk)
        assert response["ok"] is True, response
        self.task.refresh_from_db()
        self.task_2.refresh_from_db()
        created = Task.objects.get(client_id=create_item["create"]["clientId"])
        assert (created.epic_code, self.task.epic_code, self.task_2.epic_code) == ("E05", "E05", None)

        batch = self.planned(
            self.plan_task([{"update": {"id": self.gID(self.task.pk), "contract": self.gID(self.contract.pk)}}]),
        )
        assert self.apply(batch.pk)["ok"] is True
        self.task.refresh_from_db()
        assert (self.task.contract, self.task.epic_code) == (self.contract, "E05")

    def test_invalid_epic_codes(self):
        codes = ("E5", "e05", "05", "E0555", "U05", "")
        response = self.plan_task([self.create_task_item(epicCode=code) for code in codes])
        assert response["ok"] is False
        assert [(error["index"], error["field"]) for error in response["errors"]] == [
            (index, "epicCode") for index in range(len(codes))
        ]
        assert not ChangeBatch.objects.exists()

    def test_apply(self):
        create_item = self.create_task_item(estimatedHours=3)
        client_id = create_item["create"]["clientId"]
        batch = self.planned(
            self.plan_task(
                [
                    create_item,
                    {"update": {"id": self.gID(self.task.pk), "name": "Renamed", "estimatedHours": None}},
                    {"archive": self.target(self.task_2)},
                    {"unarchive": self.target(self.archived_task)},
                ],
            ),
        )
        response = self.apply(batch.pk)
        assert response["ok"] is True, response
        assert response["result"]["state"] == "APPLIED"
        created = Task.objects.get(client_id=client_id)
        assert response["result"]["createdTargets"] == [{"clientId": client_id, "id": self.gID(created.pk)}]
        assert (created.name, created.contract, created.estimated_hours, created.is_archived) == (
            "Code review",
            self.contract,
            3,
            False,
        )
        assert (created.created_by, created.modified_by) == (self.task_manager, self.task_manager)

        for task in (self.task, self.task_2, self.archived_task):
            task.refresh_from_db()
            assert (task.created_by, task.modified_by) == (self.owner, self.task_manager)
        assert (self.task.name, self.task.estimated_hours) == ("Renamed", None)
        assert self.task_2.is_archived is True
        assert self.archived_task.is_archived is False

        batch.refresh_from_db()
        assert batch.state == State.APPLIED
        assert batch.items.get(index=0).target_id == created.pk

    def test_move_to_other_contract(self):
        batch = self.planned(
            self.plan_task([{"update": {"id": self.gID(self.task.pk), "contract": self.gID(self.contract_2.pk)}}]),
        )
        assert self.apply(batch.pk)["ok"] is True
        self.task.refresh_from_db()
        assert self.task.contract == self.contract_2

    def test_changed_after_planning(self):
        batch = self.planned(
            self.plan_task(
                [
                    self.create_task_item(),
                    {"update": {"id": self.gID(self.task.pk), "name": "Renamed"}},
                    {"archive": self.target(self.task_2)},
                ],
            ),
        )
        Task.objects.filter(pk=self.task_2.pk).update(is_archived=True)
        response = self.apply(batch.pk)
        expected = [{"index": 2, "field": "id", "messages": ["The task changed after the batch was planned."]}]
        assert response["ok"] is False
        assert response["errors"] == expected
        assert response["result"]["state"] == "FAILED"
        assert response["result"]["failure"] == expected
        assert Task.objects.count() == 3
        self.task.refresh_from_db()
        assert self.task.name != "Renamed"

    def test_deleted_after_planning(self):
        batch = self.planned(self.plan_task([{"update": {"id": self.gID(self.task_2.pk), "name": "Renamed"}}]))
        self.task_2.delete()
        response = self.apply(batch.pk)
        assert response["errors"] == [
            {"index": 0, "field": "id", "messages": ["The task was deleted after the batch was planned."]},
        ]

    def test_archive_rules(self):
        task_in_archived_contract = TaskFactory.create(contract=self.archived_contract, **self.ur_kwargs)
        archived_task_in_archived_contract = TaskFactory.create(
            contract=self.archived_contract,
            is_archived=True,
            **self.ur_kwargs,
        )
        response = self.plan_task(
            [
                {"archive": self.target(self.archived_task)},
                {"unarchive": self.target(self.task)},
                self.create_task_item(contract=self.gID(self.archived_contract.pk)),
                {"update": {"id": self.gID(self.task_2.pk), "contract": self.gID(self.archived_contract.pk)}},
                {"unarchive": self.target(archived_task_in_archived_contract)},
                # A task already in an archived contract can still change and be archived
                {"update": {"id": self.gID(task_in_archived_contract.pk), "name": "Renamed"}},
            ],
        )
        assert response["ok"] is False
        assert self.errors(response) == [
            (0, "nonFieldErrors", ["The task is already archived."]),
            (1, "nonFieldErrors", ["The task is not archived."]),
            (2, "contract", ["The contract is archived."]),
            (3, "contract", ["The contract is archived."]),
            (4, "nonFieldErrors", ["The task's contract is archived. Unarchive the contract first."]),
        ]
        assert not ChangeBatch.objects.exists()

        batch = self.planned(self.plan_task([{"archive": self.target(task_in_archived_contract)}]))
        assert self.apply(batch.pk)["ok"] is True

    def test_contract_archived_after_planning(self):
        batch = self.planned(self.plan_task([self.create_task_item()]))
        Contract.objects.filter(pk=self.contract.pk).update(is_archived=True)
        response = self.apply(batch.pk)
        assert response["errors"] == [{"index": 0, "field": "contract", "messages": ["The contract is archived."]}]
        assert response["result"]["state"] == "FAILED"

    def test_apply_locks_the_contracts(self):
        batch = self.planned(
            self.plan_task(
                [
                    self.create_task_item(),
                    {"update": {"id": self.gID(self.task.pk), "contract": self.gID(self.contract_2.pk)}},
                ],
            ),
        )
        with CaptureQueriesContext(connection) as queries:
            assert self.apply(batch.pk)["ok"] is True
        # A concurrent archive of the contracts waits for the apply, so no task lands in an archived contract
        contract_ids = ", ".join(str(pk) for pk in sorted((self.contract.pk, self.contract_2.pk)))
        assert (
            f'SELECT "track_contract"."id" FROM "track_contract" WHERE "track_contract"."id" IN ({contract_ids})'
            ' ORDER BY "track_contract"."id" ASC FOR NO KEY UPDATE'
        ) in [query["sql"] for query in queries.captured_queries]

    def test_apply_locks_the_tasks_in_id_order(self):
        batch = self.planned(self.plan_task([{"archive": self.target(self.task_2)}, {"archive": self.target(self.task)}]))
        with CaptureQueriesContext(connection) as queries:
            assert self.apply(batch.pk)["ok"] is True
        assert any(
            query["sql"].startswith('SELECT "track_task"."id"')
            and query["sql"].endswith('ORDER BY "track_task"."id" ASC FOR UPDATE OF "track_task"')
            for query in queries.captured_queries
        ), [query["sql"] for query in queries.captured_queries]

    def test_client_id_rules(self):
        duplicate = new_client_id()
        response = self.plan_task(
            [
                self.create_task_item(clientId="not-a-ulid"),
                self.create_task_item(clientId=new_client_id().lower()),
                self.create_task_item(clientId=self.task.client_id),
                self.create_task_item(clientId=duplicate),
                self.create_task_item(clientId=duplicate),
                # Contracts and tasks have separate client ids
                self.create_task_item(clientId=self.contract.client_id),
            ],
        )
        assert self.errors(response) == [
            (0, "clientId", ["Must be a ULID."]),
            (1, "clientId", ["Must be a ULID."]),
            (2, "clientId", ["A task with this client id already exists."]),
            (4, "clientId", ["A task with this client id already exists."]),
        ]
        assert not ChangeBatch.objects.exists()

    def test_client_id_used_after_planning(self):
        create_item = self.create_task_item()
        batch = self.planned(self.plan_task([create_item]))
        TaskFactory.create(contract=self.contract, client_id=create_item["create"]["clientId"], **self.ur_kwargs)
        response = self.apply(batch.pk)
        assert response["errors"] == [
            {"index": 0, "field": "clientId", "messages": ["A task with this client id already exists."]},
        ]
        batch.refresh_from_db()
        assert batch.state == State.FAILED

    def test_client_id_race_fails_batch(self):
        create_item = self.create_task_item()
        batch = self.planned(
            self.plan_task([{"archive": self.target(self.task)}, create_item]),
        )
        # A concurrent apply writes the same client id after this apply's check
        other = TaskFactory.create(contract=self.contract, client_id=create_item["create"]["clientId"], **self.ur_kwargs)
        with mock.patch.object(task_handler, "used_client_id_keys", return_value=set()):
            response = self.apply(batch.pk)
        expected = [{"index": 1, "field": "clientId", "messages": ["A task with this client id already exists."]}]
        assert response["ok"] is False
        assert response["errors"] == expected
        assert response["result"]["failure"] == expected
        batch.refresh_from_db()
        assert (batch.state, batch.failure) == (State.FAILED, expected)
        assert list(Task.objects.filter(client_id=create_item["create"]["clientId"])) == [other]
        self.task.refresh_from_db()
        assert self.task.is_archived is False

    def test_client_id_cannot_change(self):
        content = self.query_check(
            PLAN_TASK,
            variables=self.plan_data([{"update": {"id": self.gID(self.task.pk), "clientId": new_client_id()}}]),
            assert_errors=True,
        )
        assert content["data"] is None
        assert not ChangeBatch.objects.exists()

    def test_at_most_1000_items(self):
        response = self.plan_task([{"archive": self.target(self.task)}] * 1001)
        assert response["errors"] == [
            {"index": None, "field": "items", "messages": ["A batch can have at most 1000 items."]},
        ]
        assert not ChangeBatch.objects.exists()

    def test_discard(self):
        batch = self.planned(self.plan_task([{"archive": self.target(self.task)}]))
        response = self.discard(batch.pk)
        assert response["ok"] is True, response
        assert response["result"]["state"] == "DISCARDED"
        assert self.apply(batch.pk)["errors"][0]["messages"] == [
            "The batch is discarded. Only a planned batch can be applied.",
        ]
        self.task.refresh_from_db()
        assert self.task.is_archived is False


class TestContractBatch(ChangeBatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.contract_manager)

    def test_contract_details(self):
        """
        A create and an update set every detail of a contract, and an update clears them
        """
        details = {
            "actualHours": 120.5,
            "slug": "app2026",
            "kind": "FIXED_PRICE",
            "status": "ACTIVE",
            "startDate": "2026-07-01",
            "endDate": "2026-12-31",
            "isCatchAll": True,
            "scope": "Booking app",
            "outOfScope": "Payments",
            "definitionOfDone": "Live",
            "clientExpectations": "Weekly calls",
            "notes": "Renewed yearly",
        }
        create_item = self.create_contract_item(**{**details, "slug": "app2027"})
        update = {"id": self.gID(self.contract.pk), **details}
        batch = self.planned(self.plan_contract([create_item, {"update": update}]))
        assert self.apply(batch.pk)["ok"] is True
        self.contract.refresh_from_db()
        assert details.items() <= contract_handler.snapshot(self.contract).items()
        created = Contract.objects.get(client_id=create_item["create"]["clientId"])
        assert {**details, "slug": "app2027"}.items() <= contract_handler.snapshot(created).items()

        texts = ("scope", "outOfScope", "definitionOfDone", "clientExpectations", "notes")
        cleared = {key: "" if key in texts else None for key in details if key != "isCatchAll"}
        batch = self.planned(self.plan_contract([{"update": {"id": self.gID(self.contract.pk), **cleared}}]))
        assert self.apply(batch.pk)["ok"] is True
        self.contract.refresh_from_db()
        assert {**cleared, "isCatchAll": True}.items() <= contract_handler.snapshot(self.contract).items()

    def test_slugs_within_a_batch(self):
        Contract.objects.filter(pk=self.contract.pk).update(slug="app2026")
        Contract.objects.filter(pk=self.contract_2.pk).update(slug="app2027")
        message = ["Another contract of the project has this slug."]

        def update(contract, **values) -> dict:
            return {"update": {"id": self.gID(contract.pk), **values}}

        deleted = ContractFactory.create(project=self.project, slug="app2028", **self.ur_kwargs)
        reuse = [{"delete": self.target(deleted)}, self.create_contract_item(slug="app2028")]
        for items, expected in (
            ([self.create_contract_item(slug="new"), self.create_contract_item(slug="new")], [1]),
            ([update(self.contract, slug="new"), update(self.contract_2, slug="new")], [1]),
            ([update(self.contract, slug="app2027"), update(self.contract_2, slug="app2026")], [0, 1]),
            ([update(self.contract, slug=None), self.create_contract_item(slug="app2026")], [1]),
            # Another project, and the contract's own slug
            ([self.create_contract_item(slug="app2026", project=self.gID(self.project_2.pk))], []),
            ([update(self.contract, slug="app2026", name="Renamed")], []),
        ):
            assert self.errors(self.plan_contract(items)) == [(index, "slug", message) for index in expected], items
        # The slug of a contract that the batch deletes is free
        assert self.apply(self.planned(self.plan_contract(reuse)).pk)["ok"] is True

    def test_slug_queries_dont_grow_with_items(self):
        def queries(count: int) -> int:
            contracts = ContractFactory.create_batch(count, project=self.project, **self.ur_kwargs)
            for contract in contracts:
                Contract.objects.filter(pk=contract.pk).update(slug=f"app{contract.pk}")
            items = [{"update": {"id": self.gID(item.pk), "slug": f"new{item.pk}"}} for item in contracts]
            with CaptureQueriesContext(connection) as captured:
                assert self.plan_contract(items)["ok"] is True
            return len(captured)

        assert queries(2) == queries(12)

    def test_contract_whose_tasks_have_a_repository_stays_in_its_project(self):
        repository = ProjectRepository.objects.create(
            project=self.project,
            url="https://github.com/org/api",
            **self.ur_kwargs,
        )
        Task.objects.filter(pk__in=(self.task.pk, self.task_2.pk)).update(repository=repository)
        items = [{"update": {"id": self.gID(self.contract.pk), "project": self.gID(self.project_2.pk)}}]
        message = (
            "2 tasks of the contract have a repository of another project. Clear these repositories on the contract's page"
            " in Django admin first."
        )
        assert self.errors(self.plan_contract(items)) == [(0, "project", [message])]
        Task.objects.update(repository=None)
        batch = self.planned(self.plan_contract(items))
        Task.objects.filter(pk=self.task.pk).update(repository=repository)
        assert [error[:2] for error in self.errors(self.apply(batch.pk))] == [(0, "project")]

    def test_context_of_batches_needs_the_scope(self):
        """
        A write scope reads the context of what it plans. The audit leaves the context out without `context:read`
        """
        Contract.objects.filter(pk=self.contract.pk).update(notes="Renewed yearly")
        data = self.plan_data([{"update": {"id": self.gID(self.contract.pk), "name": "Renamed"}}])
        content = self.token_request(PLAN_CONTRACT, [S.CONTRACT_WRITE], data, user=self.contract_manager)
        [planned] = content["data"]["private"]["planContractBatch"]["result"]["items"]
        assert planned["before"]["notes"] == "Renewed yearly"

        query = "query { private { changeBatchItems { items { before after } } } }"
        audit = {}
        for scopes in ((S.CHANGE_AUDIT_READ,), (S.CHANGE_AUDIT_READ, S.CONTEXT_READ)):
            content = self.token_request(query, list(scopes), user=self.contract_manager)
            [audit[len(scopes)]] = content["data"]["private"]["changeBatchItems"]["items"]
        context_keys = {"scope", "outOfScope", "definitionOfDone", "clientExpectations", "notes"}
        assert audit[2] == {"before": planned["before"], "after": planned["after"]}
        for key in ("before", "after"):
            assert audit[1][key] == {name: value for name, value in planned[key].items() if name not in context_keys}

    def test_invalid_contract_details(self):
        Contract.objects.filter(pk=self.contract.pk).update(slug="app2026", start_date="2026-07-01")
        response = self.plan_contract(
            [
                self.create_contract_item(slug="app2026", project=self.gID(self.contract.project_id)),
                self.create_contract_item(slug="with-hyphen"),
                self.create_contract_item(slug=""),
                self.create_contract_item(actualHours=-1),
                {"update": {"id": self.gID(self.contract.pk), "endDate": "2026-06-30"}},
            ],
        )
        assert [(error["index"], error["field"]) for error in response["errors"]] == [
            (0, "slug"),
            (1, "slug"),
            (2, "slug"),
            (3, "actualHours"),
            (4, "endDate"),
        ]

    def test_plan_stores_before_and_after(self):
        create_item = self.create_contract_item(description="Second year", totalEstimatedHours=120)
        client_id = create_item["create"]["clientId"]
        contract_before = contract_handler.snapshot(self.contract)
        response = self.plan_contract(
            [
                create_item,
                {
                    "update": {
                        "id": self.gID(self.contract.pk),
                        "project": self.gID(self.project_2.pk),
                        "totalEstimatedHours": 80,
                    },
                },
                {"archive": self.target(self.contract_2)},
                {"unarchive": self.target(self.archived_contract)},
            ],
        )
        assert response["ok"] is True, response
        assert response["result"]["kind"] == "CONTRACT"
        assert [(item["action"], item["before"], item["after"]) for item in response["result"]["items"]] == [
            (
                "CREATE",
                None,
                {
                    "name": "Support 2027",
                    "project": str(self.project.pk),
                    "description": "Second year",
                    "totalEstimatedHours": 120,
                    "actualHours": None,
                    "slug": None,
                    "kind": None,
                    "status": None,
                    "startDate": None,
                    "endDate": None,
                    "isCatchAll": False,
                    "scope": "",
                    "outOfScope": "",
                    "definitionOfDone": "",
                    "clientExpectations": "",
                    "notes": "",
                    "isArchived": False,
                    "clientId": client_id,
                },
            ),
            ("UPDATE", contract_before, {**contract_before, "project": str(self.project_2.pk), "totalEstimatedHours": 80}),
            (
                "ARCHIVE",
                contract_handler.snapshot(self.contract_2),
                {**contract_handler.snapshot(self.contract_2), "isArchived": True},
            ),
            (
                "UNARCHIVE",
                contract_handler.snapshot(self.archived_contract),
                {**contract_handler.snapshot(self.archived_contract), "isArchived": False},
            ),
        ]
        assert Contract.objects.count() == 3

    def test_validation_errors_store_nothing(self):
        response = self.plan_contract(
            [
                self.create_contract_item(),
                self.create_contract_item(project="999999"),
                {"update": {"id": self.gID(self.contract.pk), "name": ""}},
                {"unarchive": {"id": "abc"}},
            ],
        )
        assert [(error["index"], error["field"]) for error in response["errors"]] == [(1, "project"), (2, "name"), (3, "id")]
        assert response["errors"][2]["messages"] == ["Contract not found."]
        assert not ChangeBatch.objects.exists()

    def test_apply(self):
        create_item = self.create_contract_item()
        client_id = create_item["create"]["clientId"]
        batch = self.planned(
            self.plan_contract(
                [
                    create_item,
                    {
                        "update": {
                            "id": self.gID(self.contract.pk),
                            "project": self.gID(self.project_2.pk),
                            "description": "Moved",
                        },
                    },
                    {"archive": self.target(self.contract_2)},
                    {"unarchive": self.target(self.archived_contract)},
                ],
            ),
        )
        response = self.apply(batch.pk)
        assert response["ok"] is True, response
        created = Contract.objects.get(client_id=client_id)
        assert response["result"]["createdTargets"] == [{"clientId": client_id, "id": self.gID(created.pk)}]
        assert (created.name, created.project, created.created_by, created.modified_by) == (
            "Support 2027",
            self.project,
            self.contract_manager,
            self.contract_manager,
        )
        for contract in (self.contract, self.contract_2, self.archived_contract):
            contract.refresh_from_db()
            assert (contract.created_by, contract.modified_by) == (self.owner, self.contract_manager)
        assert (self.contract.project, self.contract.description) == (self.project_2, "Moved")
        assert (self.contract_2.is_archived, self.archived_contract.is_archived) == (True, False)

    def test_changed_after_planning(self):
        batch = self.planned(self.plan_contract([{"update": {"id": self.gID(self.contract.pk), "name": "Renamed"}}]))
        Contract.objects.filter(pk=self.contract.pk).update(description="Changed in admin")
        response = self.apply(batch.pk)
        assert response["errors"] == [
            {"index": 0, "field": "id", "messages": ["The contract changed after the batch was planned."]},
        ]
        assert response["result"]["state"] == "FAILED"
        self.contract.refresh_from_db()
        assert self.contract.name != "Renamed"

    def test_archive_rules(self):
        archived_contract_in_archived_project = ContractFactory.create(
            project=self.archived_project,
            is_archived=True,
            **self.ur_kwargs,
        )
        response = self.plan_contract(
            [
                {"archive": self.target(self.archived_contract)},
                {"unarchive": self.target(self.contract)},
                self.create_contract_item(project=self.gID(self.archived_project.pk)),
                {"update": {"id": self.gID(self.contract_2.pk), "project": self.gID(self.archived_project.pk)}},
                {"unarchive": self.target(archived_contract_in_archived_project)},
            ],
        )
        assert self.errors(response) == [
            (0, "nonFieldErrors", ["The contract is already archived."]),
            (1, "nonFieldErrors", ["The contract is not archived."]),
            (2, "project", ["The project is archived."]),
            (3, "project", ["The project is archived."]),
            (4, "nonFieldErrors", ["The contract's project is archived. Unarchive the project first."]),
        ]
        assert not ChangeBatch.objects.exists()

    def test_archive_keeps_tasks(self):
        batch = self.planned(self.plan_contract([{"archive": self.target(self.contract)}]))
        assert self.apply(batch.pk)["ok"] is True
        self.contract.refresh_from_db()
        assert self.contract.is_archived is True
        assert list(self.contract.tasks.order_by("pk").values_list("is_archived", flat=True)) == [False, False, True]

    def test_move_to_other_project(self):
        batch = self.planned(
            self.plan_contract([{"update": {"id": self.gID(self.contract.pk), "project": self.gID(self.project_2.pk)}}]),
        )
        assert self.apply(batch.pk)["ok"] is True
        self.contract.refresh_from_db()
        assert self.contract.project == self.project_2

    def test_project_archived_after_planning(self):
        batch = self.planned(
            self.plan_contract(
                [
                    self.create_contract_item(project=self.gID(self.project_2.pk)),
                    {"update": {"id": self.gID(self.contract.pk), "project": self.gID(self.project_2.pk)}},
                ],
            ),
        )
        Project.objects.filter(pk=self.project_2.pk).update(is_archived=True)
        response = self.apply(batch.pk)
        assert response["errors"] == [
            {"index": 0, "field": "project", "messages": ["The project is archived."]},
            {"index": 1, "field": "project", "messages": ["The project is archived."]},
        ]
        assert response["result"]["state"] == "FAILED"
        self.contract.refresh_from_db()
        assert self.contract.project == self.project

    def test_apply_locks_the_projects(self):
        batch = self.planned(
            self.plan_contract([{"update": {"id": self.gID(self.contract.pk), "project": self.gID(self.project_2.pk)}}]),
        )
        with CaptureQueriesContext(connection) as queries:
            assert self.apply(batch.pk)["ok"] is True
        project_ids = ", ".join(str(pk) for pk in sorted((self.project.pk, self.project_2.pk)))
        assert (
            f'SELECT "project_project"."id" FROM "project_project" WHERE "project_project"."id" IN ({project_ids})'
            ' ORDER BY "project_project"."id" ASC FOR NO KEY UPDATE'
        ) in [query["sql"] for query in queries.captured_queries]

    def test_client_id_rules(self):
        response = self.plan_contract(
            [
                self.create_contract_item(clientId=self.contract.client_id),
                self.create_contract_item(clientId=new_client_id().lower()),
                self.create_contract_item(clientId=self.task.client_id),
            ],
        )
        assert self.errors(response) == [
            (0, "clientId", ["A contract with this client id already exists."]),
            (1, "clientId", ["Must be a ULID."]),
        ]

    def test_client_id_race_fails_batch(self):
        create_item = self.create_contract_item()
        batch = self.planned(self.plan_contract([create_item]))
        ContractFactory.create(project=self.project, client_id=create_item["create"]["clientId"], **self.ur_kwargs)
        with mock.patch.object(contract_handler, "used_client_id_keys", return_value=set()):
            response = self.apply(batch.pk)
        assert response["errors"] == [
            {"index": 0, "field": "clientId", "messages": ["A contract with this client id already exists."]},
        ]
        assert response["result"]["state"] == "FAILED"

    def test_at_most_1000_items(self):
        response = self.plan_contract([{"archive": self.target(self.contract)}] * 1001)
        assert response["errors"] == [
            {"index": None, "field": "items", "messages": ["A batch can have at most 1000 items."]},
        ]


class TestChangeBatchPermissions(ChangeBatchTestCase):
    def task_plan_variables(self) -> dict:
        return self.plan_data([{"archive": self.target(self.task)}])

    def contract_plan_variables(self) -> dict:
        return self.plan_data([{"archive": self.target(self.contract)}])

    def time_entry_plan_variables(self) -> dict:
        return self.plan_data([{"delete": {"id": "1"}}])

    def denied(self, query: str, variables: dict) -> set[str]:
        content = self.query_check(query, variables=variables, assert_errors=True)
        assert content["data"] is None
        return self.error_messages(content)

    def test_plan_needs_the_kind_permission(self):
        for user, allowed in (
            (self.time_entry_manager, PLAN_TIME_ENTRY),
            (self.task_manager, PLAN_TASK),
            (self.contract_manager, PLAN_CONTRACT),
        ):
            self.force_login(user)
            for query, variables, message in (
                (PLAN_TIME_ENTRY, self.time_entry_plan_variables(), TIME_ENTRY_DENIED),
                (PLAN_TASK, self.task_plan_variables(), TASK_DENIED),
                (PLAN_CONTRACT, self.contract_plan_variables(), CONTRACT_DENIED),
            ):
                if query is not allowed:
                    assert self.denied(query, variables) == {message}, (user, query)
        assert not ChangeBatch.objects.exists()

    def test_superuser_plans_every_kind(self):
        self.force_login(self.superuser)
        assert self.planned(self.plan_task([{"archive": self.target(self.task)}])).kind == Kind.TASK
        assert self.planned(self.plan_contract([{"archive": self.target(self.contract)}])).kind == Kind.CONTRACT

    def test_apply_and_discard_need_the_kind_permission(self):
        both = user_with_perms("manage_tasks", "manage_contracts")
        self.force_login(both)
        task_batch = self.planned(self.plan_task([{"archive": self.target(self.task)}]))
        contract_batch = self.planned(self.plan_contract([{"archive": self.target(self.contract)}]))

        # The planner loses the task permission
        both.user_permissions.remove(Permission.objects.get(codename="manage_tasks"))
        both = type(both).objects.get(pk=both.pk)
        self.force_login(both)
        for query in (APPLY, DISCARD):
            assert self.denied(query, {"id": self.gID(task_batch.pk)}) == {TASK_DENIED}
        assert self.apply(contract_batch.pk)["ok"] is True

        self.force_login(self.user)
        for query in (APPLY, DISCARD):
            assert self.denied(query, {"id": self.gID(task_batch.pk)}) == {CHANGE_BATCH_DENIED}

        task_batch.refresh_from_db()
        assert task_batch.state == State.PLANNED
        self.task.refresh_from_db()
        assert self.task.is_archived is False

    def test_other_users_batch_is_not_found(self):
        self.force_login(self.task_manager)
        task_batch = self.planned(self.plan_task([{"archive": self.target(self.task)}]))
        variables = {"id": self.gID(task_batch.pk)}

        # Managers of other kinds get no permission error that reveals the batch
        for user in (self.time_entry_manager, self.contract_manager):
            self.force_login(user)
            assert self.apply(task_batch.pk)["errors"] == BATCH_NOT_FOUND
            assert self.discard(task_batch.pk)["errors"] == BATCH_NOT_FOUND
        self.client.logout()
        # And tokens without the kind's scope get no scope error
        for query, name in ((APPLY, "applyChangeBatch"), (DISCARD, "discardChangeBatch")):
            content = self.token_request(query, [S.CONTRACT_WRITE], variables, user=self.contract_manager)
            assert "errors" not in content, content
            assert content["data"]["private"][name]["errors"] == BATCH_NOT_FOUND

        task_batch.refresh_from_db()
        assert task_batch.state == State.PLANNED

    def test_token_plan_needs_the_kind_scope(self):
        for query, variables, user, scope, other_scope in (
            (PLAN_TASK, self.task_plan_variables(), self.task_manager, S.TASK_WRITE, S.CONTRACT_WRITE),
            (PLAN_CONTRACT, self.contract_plan_variables(), self.contract_manager, S.CONTRACT_WRITE, S.TASK_WRITE),
        ):
            for scopes in ([], [S.PROJECT_READ], [S.TIME_ENTRY_WRITE, S.CHANGE_AUDIT_READ], [other_scope]):
                content = self.token_request(query, scopes, variables, user=user)
                assert self.error_messages(content) == {f"missing scope: {scope.value}"}, (query, scopes, content)
            content = self.token_request(query, [scope], variables, user=user)
            assert "errors" not in content, content
        assert ChangeBatch.objects.count() == 2

    def test_token_user_needs_the_kind_permission(self):
        for query, variables, scope, message in (
            (PLAN_TASK, self.task_plan_variables(), S.TASK_WRITE, TASK_DENIED),
            (PLAN_CONTRACT, self.contract_plan_variables(), S.CONTRACT_WRITE, CONTRACT_DENIED),
        ):
            content = self.token_request(query, [scope], variables, user=self.time_entry_manager)
            assert self.error_messages(content) == {message}
        assert not ChangeBatch.objects.exists()

    def test_token_apply_needs_the_kind_scope(self):
        self.force_login(self.task_manager)
        batch = self.planned(self.plan_task([{"archive": self.target(self.task)}]))
        self.client.logout()
        variables = {"id": self.gID(batch.pk)}
        for query in (APPLY, DISCARD):
            content = self.token_request(query, [S.PROJECT_READ], variables, user=self.task_manager)
            assert self.error_messages(content) == {
                "missing scope: one of contract:write, deadline:write, event:write, project:write, quote:write,"
                " task:write, time_entry:write",
            }
            content = self.token_request(query, [S.CONTRACT_WRITE], variables, user=self.task_manager)
            assert self.error_messages(content) == {"missing scope: task:write"}
        content = self.token_request(APPLY, [S.TASK_WRITE], variables, user=self.task_manager)
        assert content["data"]["private"]["applyChangeBatch"]["ok"] is True, content

    def test_task_write_reads_projects(self):
        query = "query { private { tasks { items { id clientId contract { id clientId project { id } } } } } }"
        content = self.token_request(query, [S.TASK_WRITE], user=self.task_manager)
        assert "errors" not in content, content
        content = self.token_request(query, [S.CHANGE_AUDIT_READ], user=self.task_manager)
        assert self.error_messages(content) == {"missing scope: project:read"}


class TestChangeBatchVisibility(ChangeBatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.batches = {}
        for kind, actor in (
            (Kind.TIME_ENTRY, self.time_entry_manager),
            (Kind.TASK, self.task_manager),
            (Kind.CONTRACT, self.contract_manager),
        ):
            batch = ChangeBatch.objects.create(
                kind=kind,
                actor=actor,
                auth_method=ChangeBatch.AuthMethod.SESSION,
                reason="Cleanup",
            )
            ChangeBatchItem.objects.create(
                batch=batch,
                index=0,
                kind=kind,
                action=ChangeBatchItem.Action.ARCHIVE,
                target_id=self.task.pk if kind == Kind.TASK else self.contract.pk,
                user=self.user if kind == Kind.TIME_ENTRY else None,
            )
            self.batches[kind] = batch

    def kinds_seen(self, filters: dict | None = None) -> tuple[list[str], list[str]]:
        content = self.query_check(CHANGE_BATCHES, variables={"filters": filters or {}})
        batch_kinds = [item["kind"] for item in content["data"]["private"]["changeBatches"]["items"]]
        content = self.query_check(CHANGE_BATCH_ITEMS, variables={"filters": filters or {}})
        item_batches = [item["batchId"] for item in content["data"]["private"]["changeBatchItems"]["items"]]
        by_id = {self.gID(batch.pk): Kind(batch.kind).name for batch in self.batches.values()}
        return batch_kinds, [by_id[batch_id] for batch_id in item_batches]

    def test_users_see_the_kinds_they_manage(self):
        both = user_with_perms("manage_tasks", "manage_contracts")
        for user, expected in (
            (self.superuser, ["CONTRACT", "TASK", "TIME_ENTRY"]),
            (self.time_entry_manager, ["TIME_ENTRY"]),
            (self.task_manager, ["TASK"]),
            (self.contract_manager, ["CONTRACT"]),
            (both, ["CONTRACT", "TASK"]),
        ):
            self.force_login(user)
            assert self.kinds_seen() == (expected, expected), user

    def test_kind_filter(self):
        self.force_login(self.superuser)
        assert self.kinds_seen({"kind": "TASK"}) == (["TASK"], ["TASK"])
        content = self.query_check(
            CHANGE_BATCH_ITEMS,
            variables={"filters": {"kind": "CONTRACT", "targetId": self.gID(self.contract.pk)}},
        )
        items = content["data"]["private"]["changeBatchItems"]["items"]
        assert [item["batchId"] for item in items] == [self.gID(self.batches[Kind.CONTRACT].pk)]

    def test_user_without_permission_denied(self):
        self.force_login(self.user)
        for query in (CHANGE_BATCHES, CHANGE_BATCH_ITEMS):
            content = self.query_check(query, variables={"filters": {}}, assert_errors=True)
            assert self.error_messages(content) == {CHANGE_BATCH_DENIED}

    def test_token_sees_the_kinds_its_user_manages(self):
        content = self.token_request(CHANGE_BATCHES, [S.CHANGE_AUDIT_READ], user=self.contract_manager)
        assert [item["kind"] for item in content["data"]["private"]["changeBatches"]["items"]] == ["CONTRACT"]
        content = self.token_request(CHANGE_BATCHES, [S.CONTRACT_WRITE], user=self.contract_manager)
        assert self.error_messages(content) == {"missing scope: change_audit:read"}


def non_ascii_digits(value: int) -> str:
    """
    `value` in Arabic-Indic digits, which `int()` reads as the same number
    """
    return "".join(chr(0x660 + int(digit)) for digit in str(value))


class TestBatchInputChecks(ChangeBatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.superuser)

    def test_estimated_hours_bounds(self):
        response = self.plan_task(
            [
                self.create_task_item(estimatedHours=1e23),
                self.create_task_item(estimatedHours=-1),
                {"update": {"id": self.gID(self.task.pk), "estimatedHours": 1_000_001}},
                self.create_task_item(estimatedHours=1_000_000),
            ],
        )
        assert self.errors(response) == [
            (0, "estimatedHours", ["Ensure this value is less than or equal to 1000000."]),
            (1, "estimatedHours", ["Ensure this value is greater than or equal to 0."]),
            (2, "estimatedHours", ["Ensure this value is less than or equal to 1000000."]),
        ]
        response = self.plan_contract(
            [
                self.create_contract_item(totalEstimatedHours=1e23),
                {"update": {"id": self.gID(self.contract.pk), "totalEstimatedHours": -0.5}},
            ],
        )
        assert self.errors(response) == [
            (0, "totalEstimatedHours", ["Ensure this value is less than or equal to 1000000."]),
            (1, "totalEstimatedHours", ["Ensure this value is greater than or equal to 0."]),
        ]

    def test_batch_changes_task_with_large_estimated_hours(self):
        """
        The JSON column reads 1e23 back as the integer 10**23, which differs from the float 1e23
        """
        Task.objects.filter(pk=self.task.pk).update(estimated_hours=1e23)
        Contract.objects.filter(pk=self.contract.pk).update(total_estimated_hours=1e23)
        for plan, target, name in (
            (self.plan_task, self.task, "Renamed task"),
            (self.plan_contract, self.contract, "Renamed contract"),
        ):
            batch = self.planned(plan([{"update": {"id": self.gID(target.pk), "name": name}}]))
            response = self.apply(batch.pk)
            assert response["ok"] is True, response
            target.refresh_from_db()
            assert target.name == name

    def test_ids_are_ascii_digits(self):
        task_id = self.task.pk
        response = self.plan_task(
            [
                {"update": {"id": non_ascii_digits(task_id), "name": "Renamed"}},
                {"update": {"id": "_".join(str(task_id)) if task_id >= 10 else f"0_{task_id}", "name": "Renamed"}},
                {"update": {"id": f" {task_id}", "name": "Renamed"}},
                {"update": {"id": f"+{task_id}", "name": "Renamed"}},
                {"archive": {"id": non_ascii_digits(task_id)}},
                {"restore": {"itemId": non_ascii_digits(task_id)}},
                self.create_task_item(contract=non_ascii_digits(self.contract.pk)),
                {"update": {"id": self.gID(self.task_2.pk), "contract": f"{self.contract_2.pk} "}},
            ],
        )
        not_found = ["Task not found."]
        assert self.errors(response) == [
            (0, "id", not_found),
            (1, "id", not_found),
            (2, "id", not_found),
            (3, "id", not_found),
            (4, "id", not_found),
            (5, "itemId", ["Delete item not found."]),
            (6, "contract", ["Incorrect type. Expected pk value, received str."]),
            (7, "contract", ["Incorrect type. Expected pk value, received str."]),
        ]

    def test_ids_with_leading_zeros(self):
        batch = self.planned(
            self.plan_task([{"update": {"id": f"0{self.task.pk}", "contract": f"0{self.contract_2.pk}"}}]),
        )
        assert list(batch.items.values_list("target_id", "after__contract")) == [(self.task.pk, str(self.contract_2.pk))]

    def test_text_a_column_cannot_store(self):
        response = self.plan_task([self.create_task_item()], reason="Split\x00", clientLabel="script\x00")
        assert self.errors(response) == [
            (None, "reason", ["Null characters are not allowed."]),
            (None, "clientLabel", ["Null characters are not allowed."]),
        ]
        response = self.plan_task([self.create_task_item()], reason="Split \ud83d")
        assert self.errors(response) == [(None, "reason", ["Surrogate characters are not allowed: U+D83D."])]
        response = self.plan_task(
            [
                self.create_task_item(),
                self.create_task_item(clientId="\x00"),
                self.create_task_item(name="Code\x00review"),
                {"update": {"id": self.gID(self.task.pk), "name": "\x00"}},
            ],
        )
        assert self.errors(response) == [
            (1, "clientId", ["Null characters are not allowed."]),
            (2, "name", ["Null characters are not allowed."]),
            (3, "name", ["Null characters are not allowed."]),
        ]
        response = self.plan_contract([self.create_contract_item(description="Yearly\x00", clientId="\x00")])
        assert self.errors(response) == [
            (0, "description", ["Null characters are not allowed."]),
            (0, "clientId", ["Null characters are not allowed."]),
        ]
        assert not ChangeBatch.objects.exists()
