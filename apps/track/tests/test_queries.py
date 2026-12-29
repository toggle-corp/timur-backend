import typing

from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import TimeEntry
from apps.user.factories import UserFactory
from main.tests import TestCase


class TestEntryQuery(TestCase):
    class Query:
        ALL_ACTIVE_CONTRACTS = """
            query MyQuery {
              private {
                allActiveContracts {
                  id
                  clientId
                  isArchived
                  name
                  projectId
                  totalEstimatedHours
                  totalTasksEstimatedHours
                  project {
                    id
                    name
                  }
                }
              }
            }
        """

        ALL_ACTIVE_TASKS = """
            query MyQuery {
              private {
                allActiveTasks {
                  id
                  clientId
                  isArchived
                  name
                  contractId
                  contract {
                    id
                    name
                  }
                  estimatedHours
                }
              }
            }
        """

        MY_TIME_ENTRIES = """
            query MyQuery($date: Date!) {
              private {
                myTimeEntries(date: $date) {
                  id
                  date
                  taskId
                  task {
                    id
                    name
                  }
                  type
                  typeDisplay
                  userId
                  user {
                    id
                    displayName
                  }
                  status
                  duration
                  description
                  startTime
                }
              }
            }
        """

    @classmethod
    @typing.override
    def setUpClass(cls):
        super().setUpClass()
        cls.user = UserFactory.create()
        cls.user_2 = UserFactory.create()
        cls.ur_kwargs = dict(created_by=cls.user, modified_by=cls.user)
        cls.client = ClientFactory.create(**cls.ur_kwargs)
        cls.contractor = ContractorFactory.create(**cls.ur_kwargs)

        cls.project = ProjectFactory.create(
            project_client=cls.client,
            contractor=cls.contractor,
            **cls.ur_kwargs,
        )

        # Contracts
        cls.active_contracts = ContractFactory.create_batch(
            5,
            project=cls.project,
            **cls.ur_kwargs,
        )
        cls.archived_contracts = ContractFactory.create_batch(
            5,
            project=cls.project,
            is_archived=True,
            **cls.ur_kwargs,
        )

        # Tasks
        cls.active_tasks = TaskFactory.create_batch(
            5,
            **cls.ur_kwargs,
            contract=cls.active_contracts[0],
            estimated_hours=10,
        )
        cls.archived_tasks = TaskFactory.create_batch(
            5,
            **cls.ur_kwargs,
            contract=cls.active_contracts[0],
            is_archived=True,
            estimated_hours=20,
        )

    def test_active_contracts(self):
        # Without authentication -----
        content = self.query_check(
            self.Query.ALL_ACTIVE_CONTRACTS,
            assert_errors=True,
        )
        assert content["data"] is None

        # With authentication -----
        self.force_login(self.user)
        content = self.query_check(self.Query.ALL_ACTIVE_CONTRACTS)
        assert content["data"]["private"]["allActiveContracts"] == [
            dict(
                id=self.gID(contract.pk),
                clientId=contract.client_id,
                isArchived=contract.is_archived,
                name=contract.name,
                projectId=self.gID(contract.project_id),
                totalEstimatedHours=contract.total_estimated_hours,
                totalTasksEstimatedHours=sum(
                    [
                        task.estimated_hours
                        for task in contract.tasks.all()
                        # if not task.is_archived
                    ],
                ),
                project=dict(
                    id=self.gID(contract.project.id),
                    name=contract.project.name,
                ),
            )
            for contract in self.active_contracts[::-1]
        ]

    def test_active_contracts_tasks_without_estimates(self):
        no_estimate_contract = ContractFactory.create(project=self.project, **self.ur_kwargs)
        TaskFactory.create_batch(2, contract=no_estimate_contract, estimated_hours=None, **self.ur_kwargs)
        mixed_contract = ContractFactory.create(project=self.project, **self.ur_kwargs)
        TaskFactory.create(contract=mixed_contract, estimated_hours=None, **self.ur_kwargs)
        TaskFactory.create(contract=mixed_contract, estimated_hours=7.5, **self.ur_kwargs)

        self.force_login(self.user)
        content = self.query_check(self.Query.ALL_ACTIVE_CONTRACTS)
        totals = {
            contract["id"]: contract["totalTasksEstimatedHours"]
            for contract in content["data"]["private"]["allActiveContracts"]
        }
        assert totals[self.gID(no_estimate_contract.pk)] == 0
        assert totals[self.gID(mixed_contract.pk)] == 7.5

    def test_active_tasks(self):
        # Without authentication -----
        content = self.query_check(
            self.Query.ALL_ACTIVE_TASKS,
            assert_errors=True,
        )
        assert content["data"] is None

        # With authentication -----
        self.force_login(self.user)
        content = self.query_check(self.Query.ALL_ACTIVE_TASKS)
        assert content["data"]["private"]["allActiveTasks"] == [
            dict(
                id=self.gID(task.pk),
                clientId=task.client_id,
                isArchived=task.is_archived,
                name=task.name,
                contractId=self.gID(task.contract_id),
                estimatedHours=task.estimated_hours,
                contract=dict(
                    id=self.gID(task.contract.id),
                    name=task.contract.name,
                ),
            )
            for task in self.active_tasks[::-1]
        ]

    def test_my_time_entries(self):
        # Dataset
        # -- MY
        tasks = [
            (5, self.active_tasks[0]),
            (4, self.active_tasks[1]),
            (3, self.archived_tasks[0]),
            (2, self.archived_tasks[1]),
        ]
        date = "2024-01-01"
        time_entries = []
        for count, task in tasks:
            common_kwargs = dict(
                user=self.user,
                type=TimeEntry.Type.DEVELOPMENT,
                duration=45,
                task=task,
                date=date,
            )
            time_entries.extend(TimeEntryFactory.create_batch(count, **common_kwargs))
            # Noise data
            # -- Another date
            TimeEntryFactory.create_batch(count, **{**common_kwargs, "date": "2024-01-07"})
            # -- Another user
            TimeEntryFactory.create_batch(count, **{**common_kwargs, "user": self.user_2})

        # Without authentication -----
        content = self.query_check(
            self.Query.MY_TIME_ENTRIES,
            assert_errors=True,
        )
        assert content["data"] is None

        # With authentication -----
        self.force_login(self.user)
        content = self.query_check(self.Query.MY_TIME_ENTRIES, variables={"date": date})
        self.maxDiff = None

        assert content["data"]["private"]["myTimeEntries"] == [
            dict(
                id=self.gID(entry.pk),
                date=date,
                taskId=self.gID(entry.task_id),
                task=dict(
                    id=self.gID(entry.task.id),
                    name=self.gID(entry.task.name),
                ),
                type=self.genum(entry.type),
                typeDisplay=entry.type.label,
                userId=self.gID(self.user.id),
                user=dict(
                    id=self.gID(self.user.id),
                    displayName=self.gID(self.user.display_name),
                ),
                status=self.genum(entry.status),
                duration=45,
                description=None,
                startTime=None,
            )
            for entry in time_entries[::-1]
        ]

    # TODO:
    # - Client
    # - Clients
    # - Contractors
    # - Contractor
    # - TimeEntrys


class TestAllUsersTimeEntriesQuery(TestCase):
    """
    `timeEntries` returns every user's entries, to superusers and users who can manage all time entries.
    """

    TIME_ENTRIES = """
        query ($filters: TimeEntryFilter, $pagination: OffsetPaginationInput) {
          private {
            timeEntries(filters: $filters, pagination: $pagination) {
              count
              limit
              offset
              items {
                id
              }
            }
          }
        }
    """

    @classmethod
    @typing.override
    def setUpClass(cls):
        super().setUpClass()
        cls.user = UserFactory.create()
        cls.superuser = UserFactory.create(is_superuser=True)
        cls.manager = UserFactory.create()
        cls.manager.user_permissions.add(Permission.objects.get(codename="manage_all_time_entries"))
        ur_kwargs = dict(created_by=cls.user, modified_by=cls.user)
        cls.projects = [
            ProjectFactory.create(
                project_client=ClientFactory.create(**ur_kwargs),
                contractor=ContractorFactory.create(**ur_kwargs),
                **ur_kwargs,
            )
            for _ in range(2)
        ]
        cls.contracts = [ContractFactory.create(project=project, **ur_kwargs) for project in cls.projects]
        cls.tasks = [TaskFactory.create(contract=contract, **ur_kwargs) for contract in cls.contracts]
        cls.time_entries = [
            TimeEntryFactory.create(user=cls.user, task=cls.tasks[0], date="2024-01-10"),
            TimeEntryFactory.create(user=cls.superuser, task=cls.tasks[0], date="2024-01-10"),
            TimeEntryFactory.create(user=cls.manager, task=cls.tasks[1], date="2024-01-12"),
        ]

    def _time_entries(self, filters: dict | None = None, pagination: dict | None = None) -> dict:
        content = self.query_check(self.TIME_ENTRIES, variables={"filters": filters, "pagination": pagination})
        return content["data"]["private"]["timeEntries"]

    def _time_entry_ids(self, filters: dict) -> set[str | None]:
        return {item["id"] for item in self._time_entries(filters)["items"]}

    def _ids(self, *indexes: int) -> set[str | None]:
        return {self.gID(self.time_entries[index].pk) for index in indexes}

    def test_denied_for_other_users(self):
        self.force_login(self.user)
        content = self.query_check(self.TIME_ENTRIES, assert_errors=True)
        assert content["data"] is None
        assert [error["message"] for error in content["errors"]] == [
            "Only users who can manage all time entries can access this",
        ]

    def test_allowed_for_superusers_and_managers(self):
        for user in (self.superuser, self.manager):
            self.force_login(user)
            assert self._time_entry_ids({}) == self._ids(0, 1, 2)

    def test_filters(self):
        self.force_login(self.manager)
        assert self._time_entry_ids({"users": [self.gID(self.user.pk), self.gID(self.manager.pk)]}) == self._ids(0, 2)
        assert self._time_entry_ids({"projects": [self.gID(self.projects[1].pk)]}) == self._ids(2)
        assert self._time_entry_ids({"contracts": [self.gID(self.contracts[0].pk)]}) == self._ids(0, 1)
        assert self._time_entry_ids({"tasks": [self.gID(self.tasks[1].pk)]}) == self._ids(2)
        assert self._time_entry_ids({"date": {"range": {"start": "2024-01-11", "end": "2024-01-31"}}}) == self._ids(2)
        assert self._time_entry_ids({"date": {"gte": "2024-01-01", "lte": "2024-01-10"}}) == self._ids(0, 1)
        assert (
            self._time_entry_ids(
                {"users": [self.gID(self.user.pk)], "tasks": [self.gID(self.tasks[1].pk)]},
            )
            == set()
        )

    def test_pagination(self):
        self.force_login(self.manager)
        # Newest first by default
        newest_first = [self.gID(entry.pk) for entry in self.time_entries[::-1]]
        pages = [self._time_entries(pagination={"offset": offset, "limit": 2}) for offset in (0, 2)]
        assert [(page["count"], page["limit"], page["offset"]) for page in pages] == [(3, 2, 0), (3, 2, 2)]
        assert [item["id"] for page in pages for item in page["items"]] == newest_first
        # The count is of the filtered entries, before paging
        page = self._time_entries({"tasks": [self.gID(self.tasks[0].pk)]}, {"offset": 1, "limit": 1})
        assert (page["count"], [item["id"] for item in page["items"]]) == (2, [self.gID(self.time_entries[0].pk)])


class TestTimeEntriesPageSize(TestCase):
    """
    `timeEntries` returns up to 1000 entries per page; other paginated fields keep the global maximum.
    """

    TIME_ENTRIES = """
        query ($pagination: OffsetPaginationInput) {
          private {
            timeEntries(pagination: $pagination) {
              count
              limit
              offset
              items {
                id
                clientId
                date
                createdAt
                userId
                taskId
                status
                statusDisplay
                type
                typeDisplay
                duration
                description
                startTime
                user {
                  id
                  displayName
                }
                task {
                  id
                  name
                  contract {
                    id
                    name
                  }
                }
              }
            }
          }
        }
    """

    TASKS = """
        query ($pagination: OffsetPaginationInput) {
          private {
            tasks(pagination: $pagination) {
              count
              limit
              items {
                id
              }
            }
          }
        }
    """

    @classmethod
    @typing.override
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = UserFactory.create()
        cls.manager.user_permissions.add(Permission.objects.get(codename="manage_all_time_entries"))
        users = UserFactory.create_batch(5)
        ur_kwargs = dict(created_by=cls.manager, modified_by=cls.manager)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        contracts = ContractFactory.create_batch(5, project=project, **ur_kwargs)
        tasks = [TaskFactory.create(contract=contracts[index % 5], **ur_kwargs) for index in range(101)]
        TimeEntry.objects.bulk_create(
            TimeEntry(
                user=users[index % 5],
                task=tasks[index % 5],
                date="2024-01-10",
                type=TimeEntry.Type.DEVELOPMENT,
                status=TimeEntry.Status.TODO,
                client_id=f"client-id-{index}",
                duration=30,
            )
            for index in range(1001)
        )

    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.manager)

    def _time_entries(self, pagination: dict | None) -> dict:
        content = self.query_check(self.TIME_ENTRIES, variables={"pagination": pagination})
        return content["data"]["private"]["timeEntries"]

    def test_default_limit(self):
        page = self._time_entries(None)
        assert (page["count"], page["limit"], len(page["items"])) == (1001, 50, 50)

    def test_limit_up_to_1000(self):
        page = self._time_entries({"offset": 0, "limit": 1000})
        assert (page["count"], page["limit"], len(page["items"])) == (1001, 1000, 1000)

    def test_limit_capped_at_1000(self):
        page = self._time_entries({"offset": 0, "limit": 5000})
        assert (page["count"], page["limit"], len(page["items"])) == (1001, 1000, 1000)

    def test_negative_pagination_rejected(self):
        for query in (self.TIME_ENTRIES, self.TASKS):
            for pagination, message in (
                ({"offset": -1, "limit": 10}, "Pagination offset can't be negative."),
                ({"offset": 0, "limit": -2}, "Pagination limit can't be negative."),
            ):
                with self.assertLogs("strawberry.execution", level="DEBUG") as logs:
                    content = self.query_check(query, variables={"pagination": pagination}, assert_errors=True)
                assert [error["message"] for error in content["errors"]] == [message]
                assert [record.levelname for record in logs.records] == ["INFO"]

    def test_limit_zero_returns_only_the_count(self):
        page = self._time_entries({"offset": 0, "limit": 0})
        assert (page["count"], page["limit"], page["items"]) == (1001, 0, [])

    def test_query_count_does_not_grow_with_page_size(self):
        query_counts = []
        for limit in (10, 1000):
            with CaptureQueriesContext(connection) as queries:
                page = self._time_entries({"offset": 0, "limit": limit})
            assert len(page["items"]) == limit
            query_counts.append(len(queries.captured_queries))
        # Request setup (events, session, user, permissions), count, page,
        # and one dataloader query each for users, tasks and contracts
        assert query_counts == [10, 10]

    def test_other_fields_capped_at_100(self):
        content = self.query_check(self.TASKS, variables={"pagination": {"offset": 0, "limit": 1000}})
        page = content["data"]["private"]["tasks"]
        assert (page["count"], page["limit"], len(page["items"])) == (101, 100, 100)


class TestTimeEntriesPagingInNonUniqueOrder(TestCase):
    """
    Paging `timeEntries` in an order with ties (many entries per date) returns every entry exactly once.
    """

    TIME_ENTRIES = """
        query ($order: TimeEntryOrder, $pagination: OffsetPaginationInput) {
          private {
            timeEntries(order: $order, pagination: $pagination) {
              count
              items {
                id
                date
              }
            }
          }
        }
    """

    @classmethod
    @typing.override
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = UserFactory.create()
        cls.manager.user_permissions.add(Permission.objects.get(codename="manage_all_time_entries"))
        ur_kwargs = dict(created_by=cls.manager, modified_by=cls.manager)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        task = TaskFactory.create(contract=ContractFactory.create(project=project, **ur_kwargs), **ur_kwargs)
        cls.time_entries = TimeEntry.objects.bulk_create(
            TimeEntry(
                user=cls.manager,
                task=task,
                date=f"2024-01-{10 + index % 3}",
                type=TimeEntry.Type.DEVELOPMENT,
                status=TimeEntry.Status.TODO,
                client_id=f"client-id-{index}",
                duration=30,
            )
            for index in range(600)
        )

    def test_every_entry_once_across_pages(self):
        self.force_login(self.manager)
        limit = 25
        for order in ({"date": "ASC"}, {"date": "DESC"}):
            ids, dates = [], []
            offset, count = 0, None
            while count is None or offset < count:
                content = self.query_check(
                    self.TIME_ENTRIES,
                    variables={"order": order, "pagination": {"offset": offset, "limit": limit}},
                )
                page = content["data"]["private"]["timeEntries"]
                count = page["count"]
                ids.extend(item["id"] for item in page["items"])
                dates.extend(item["date"] for item in page["items"])
                offset += limit
            assert count == len(ids) == len(self.time_entries), order
            assert set(ids) == {self.gID(entry.pk) for entry in self.time_entries}, order
            assert dates == sorted(dates, reverse=order["date"] == "DESC"), order


class TestDailySummaryQuery(TestCase):
    DAILY_SUMMARY = """
        query ($dateGte: Date!, $dateLte: Date!) {
          private {
            dailySummary(dateGte: $dateGte, dateLte: $dateLte) {
              id
            }
          }
        }
    """

    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(UserFactory.create())

    def test_range_up_to_366_days(self):
        content = self.query_check(self.DAILY_SUMMARY, variables={"dateGte": "2024-01-01", "dateLte": "2024-12-31"})
        assert len(content["data"]["private"]["dailySummary"]) == 366

    def test_range_over_366_days_rejected(self):
        content = self.query_check(
            self.DAILY_SUMMARY,
            variables={"dateGte": "2024-01-01", "dateLte": "2025-01-01"},
            assert_errors=True,
        )
        assert [error["message"] for error in content["errors"]] == ["Date range can be at most 366 days."]
