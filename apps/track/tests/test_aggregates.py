import datetime
import typing

from django.contrib.auth.models import Permission

from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import TimeEntry
from apps.user.factories import UserFactory
from apps.user.models import User
from main.tests import TestCase

Status = TimeEntry.Status
Type = TimeEntry.Type


class TestTimeEntryAggregatesQuery(TestCase):
    """
    `timeEntryAggregates` sums every user's entries, for superusers and users who can manage all time entries.

    Fixture (2024-01-01 is a Monday), range 2024-01-01..2024-02-29:

    | entry | date       | user | task (project, client) | duration | adjustment | billable | status | type        |
    |-------|------------|------|------------------------|----------|------------|----------|--------|-------------|
    | 0     | 2024-01-01 | dev  | 0 (0, 0)               | 60       |            | yes      | DONE   | DEVELOPMENT |
    | 1     | 2024-01-01 | dev  | 1 (1, 1)               | 30       | 15         | yes      | DONE   | DEVELOPMENT |
    | 2     | 2024-01-02 | des  | 0 (0, 0)               | 120      | -20        | no       | DOING  | DESIGN      |
    | 3     | 2024-01-06 | des  | 0 (0, 0)               |          |            | yes      | TODO   |             |
    | 4     | 2024-02-05 | dev  | 0 (0, 0)               | 90       |            | yes      | DONE   | REVIEW      |
    | 5     | 2024-02-07 | none | 1 (1, 1)               | 0        |            | yes      | DONE   | DEVELOPMENT |

    Plus one entry outside the range (2023-12-31).
    """

    QUERY = """
        query (
          $dateGte: Date!
          $dateLte: Date!
          $groupBy: [TimeEntryAggregateGroupByEnum!]!
          $filters: TimeEntryFilter
          $having: TimeEntryAggregateHavingInput
          $order: [TimeEntryAggregateOrderInput!]
          $pagination: OffsetPaginationInput
        ) {
          private {
            timeEntryAggregates(
              dateGte: $dateGte
              dateLte: $dateLte
              groupBy: $groupBy
              filters: $filters
              having: $having
              order: $order
              pagination: $pagination
            ) {
              limit
              offset
              totalRows
              rows {
                ...Row
              }
              totals {
                ...Row
              }
            }
          }
        }

        fragment Row on TimeEntryAggregateRowType {
          userId
          department
          projectId
          contractId
          taskId
          clientId
          date
          week
          month
          year
          weekday
          type
          status
          isBillable
          entryCount
          totalMinutes
          adjustedMinutes
          billableMinutes
          emptyDurationCount
          userCount
          projectCount
          dayCount
          firstDate
          lastDate
        }
    """

    NESTED = """
        query ($groupBy: [TimeEntryAggregateGroupByEnum!]!) {
          private {
            timeEntryAggregates(dateGte: "2024-01-01", dateLte: "2024-02-29", groupBy: $groupBy) {
              rows {
                user { id }
                project { id }
                contract { id }
                task { id }
                client { id }
                totalMinutes
              }
            }
          }
        }
    """

    KEYS = (
        "userId",
        "department",
        "projectId",
        "contractId",
        "taskId",
        "clientId",
        "date",
        "week",
        "month",
        "year",
        "weekday",
        "type",
        "status",
        "isBillable",
    )

    @classmethod
    @typing.override
    def setUpClass(cls):
        super().setUpClass()
        cls.user = UserFactory.create()
        cls.superuser = UserFactory.create(is_superuser=True)
        cls.manager = UserFactory.create()
        cls.manager.user_permissions.add(Permission.objects.get(codename="manage_all_time_entries"))

        cls.dev = UserFactory.create(department=User.Department.DEVELOPMENT)
        cls.des = UserFactory.create(department=User.Department.DESIGN)
        cls.none = UserFactory.create(department=None)

        ur_kwargs = dict(created_by=cls.user, modified_by=cls.user)
        cls.clients = [ClientFactory.create(**ur_kwargs) for _ in range(2)]
        cls.projects = [
            ProjectFactory.create(project_client=client, contractor=ContractorFactory.create(**ur_kwargs), **ur_kwargs)
            for client in cls.clients
        ]
        cls.contracts = [ContractFactory.create(project=project, **ur_kwargs) for project in cls.projects]
        cls.tasks = [TaskFactory.create(contract=contract, **ur_kwargs) for contract in cls.contracts]

        t0, t1 = cls.tasks
        rows = [
            ("2024-01-01", cls.dev, t0, 60, None, True, Status.DONE, Type.DEVELOPMENT),
            ("2024-01-01", cls.dev, t1, 30, 15, True, Status.DONE, Type.DEVELOPMENT),
            ("2024-01-02", cls.des, t0, 120, -20, False, Status.DOING, Type.DESIGN),
            ("2024-01-06", cls.des, t0, None, None, True, Status.TODO, None),
            ("2024-02-05", cls.dev, t0, 90, None, True, Status.DONE, Type.REVIEW),
            ("2024-02-07", cls.none, t1, 0, None, True, Status.DONE, Type.DEVELOPMENT),
            # Outside the range
            ("2023-12-31", cls.dev, t0, 500, None, True, Status.DONE, Type.DEVELOPMENT),
        ]
        cls.entries = [
            TimeEntryFactory.create(
                date=date,
                user=user,
                task=task,
                duration=duration,
                duration_adjustment=adjustment,
                is_billable=billable,
                status=status,
                type=type_,
                description=f"Entry {index}" if index != 3 else "",
            )
            for index, (date, user, task, duration, adjustment, billable, status, type_) in enumerate(rows)
        ]

    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.manager)

    def _aggregates(
        self,
        group_by: list[str],
        date_gte: str = "2024-01-01",
        date_lte: str = "2024-02-29",
        assert_errors: bool = False,
        **variables,
    ) -> dict:
        content = self.query_check(
            self.QUERY,
            variables={"dateGte": date_gte, "dateLte": date_lte, "groupBy": group_by, **variables},
            assert_errors=assert_errors,
        )
        if assert_errors:
            return content
        return content["data"]["private"]["timeEntryAggregates"]

    def _totals_by_key(self, group_by: str, **variables) -> dict:
        """
        totalMinutes per group key, in row order
        """
        key = {"USER": "userId", "PROJECT": "projectId", "CONTRACT": "contractId", "TASK": "taskId"}.get(group_by)
        key = key or {"CLIENT": "clientId", "IS_BILLABLE": "isBillable"}.get(group_by) or group_by.lower()
        rows = self._aggregates([group_by], **variables)["rows"]
        return {row[key]: row["totalMinutes"] for row in rows}

    def _empty_keys(self, **keys) -> dict:
        return {key: keys.get(key) for key in self.KEYS}

    def test_denied_for_other_users(self):
        self.force_login(self.user)
        content = self._aggregates(["USER"], assert_errors=True)
        assert content["data"] is None
        assert [error["message"] for error in content["errors"]] == [
            "Only users who can view or manage all time entries can access this",
        ]

    def test_allowed_for_superusers_and_managers(self):
        for user in (self.superuser, self.manager):
            self.force_login(user)
            assert self._aggregates([])["totals"]["entryCount"] == 6

    def test_totals(self):
        result = self._aggregates(["USER"])
        assert result["totals"] == {
            **self._empty_keys(),
            "entryCount": 6,
            "totalMinutes": 300,
            "adjustedMinutes": 295,
            "billableMinutes": 195,
            "emptyDurationCount": 2,
            "userCount": 3,
            "projectCount": 2,
            "dayCount": 5,
            "firstDate": "2024-01-01",
            "lastDate": "2024-02-07",
        }

    def test_group_by_user(self):
        result = self._aggregates(["USER"])
        assert (result["totalRows"], result["limit"], result["offset"]) == (3, 1000, 0)
        assert result["rows"] == [
            {
                **self._empty_keys(userId=self.gID(self.dev.pk)),
                "entryCount": 3,
                "totalMinutes": 180,
                "adjustedMinutes": 195,
                "billableMinutes": 195,
                "emptyDurationCount": 0,
                "userCount": 1,
                "projectCount": 2,
                "dayCount": 2,
                "firstDate": "2024-01-01",
                "lastDate": "2024-02-05",
            },
            {
                **self._empty_keys(userId=self.gID(self.des.pk)),
                "entryCount": 2,
                "totalMinutes": 120,
                "adjustedMinutes": 100,
                "billableMinutes": 0,
                "emptyDurationCount": 1,
                "userCount": 1,
                "projectCount": 1,
                "dayCount": 2,
                "firstDate": "2024-01-02",
                "lastDate": "2024-01-06",
            },
            {
                **self._empty_keys(userId=self.gID(self.none.pk)),
                "entryCount": 1,
                "totalMinutes": 0,
                "adjustedMinutes": 0,
                "billableMinutes": 0,
                "emptyDurationCount": 1,
                "userCount": 1,
                "projectCount": 1,
                "dayCount": 1,
                "firstDate": "2024-02-07",
                "lastDate": "2024-02-07",
            },
        ]

    def test_group_by_project_and_month(self):
        p0, p1 = (self.gID(project.pk) for project in self.projects)
        rows = self._aggregates(["PROJECT", "MONTH"])["rows"]
        assert [
            (row["projectId"], row["month"], row["entryCount"], row["totalMinutes"], row["userCount"]) for row in rows
        ] == [
            (p0, "2024-01-01", 3, 180, 2),
            (p0, "2024-02-01", 1, 90, 1),
            (p1, "2024-01-01", 1, 30, 1),
            (p1, "2024-02-01", 1, 0, 1),
        ]
        assert all(row["userId"] is None and row["date"] is None for row in rows)

    def test_group_by_each_dimension(self):
        ids = self.gID
        expected = {
            "USER": {ids(self.dev.pk): 180, ids(self.des.pk): 120, ids(self.none.pk): 0},
            "DEPARTMENT": {"DESIGN": 120, "DEVELOPMENT": 180, None: 0},
            "PROJECT": {ids(self.projects[0].pk): 270, ids(self.projects[1].pk): 30},
            "CONTRACT": {ids(self.contracts[0].pk): 270, ids(self.contracts[1].pk): 30},
            "TASK": {ids(self.tasks[0].pk): 270, ids(self.tasks[1].pk): 30},
            "CLIENT": {ids(self.clients[0].pk): 270, ids(self.clients[1].pk): 30},
            "DATE": {"2024-01-01": 90, "2024-01-02": 120, "2024-01-06": 0, "2024-02-05": 90, "2024-02-07": 0},
            "WEEK": {"2024-01-01": 210, "2024-02-05": 90},
            "MONTH": {"2024-01-01": 210, "2024-02-01": 90},
            "YEAR": {2024: 300},
            "WEEKDAY": {1: 180, 2: 120, 3: 0, 6: 0},
            "TYPE": {"DESIGN": 120, "DEVELOPMENT": 90, "REVIEW": 90, None: 0},
            "STATUS": {"DOING": 120, "DONE": 180, "TODO": 0},
            "IS_BILLABLE": {False: 120, True: 180},
        }
        for group_by, totals in expected.items():
            assert self._totals_by_key(group_by) == totals, group_by

    def test_group_by_billed_contract(self):
        """
        An entry counts for the contract it is billed to, else for the contract of its task
        """
        query = """
            query {
              private {
                timeEntryAggregates(dateGte: "2024-01-01", dateLte: "2024-02-29", groupBy: [BILLED_CONTRACT]) {
                  rows { billedContractId totalMinutes }
                }
              }
            }
        """
        first, second = (self.gID(contract.pk) for contract in self.contracts)
        for billed_contract, expected in ((None, {first: 270, second: 30}), (self.contracts[0], {first: 300, second: 0})):
            TimeEntry.objects.filter(pk=self.entries[1].pk).update(billed_contract=billed_contract)
            rows = self.query_check(query)["data"]["private"]["timeEntryAggregates"]["rows"]
            assert {row["billedContractId"]: row["totalMinutes"] for row in rows} == expected

    def test_group_by_nothing(self):
        result = self._aggregates([])
        assert result["totalRows"] == 1
        assert result["rows"] == [result["totals"]]
        # No entries: no rows
        result = self._aggregates([], date_gte="2025-01-01", date_lte="2025-01-31")
        assert (result["totalRows"], result["rows"], result["totals"]["entryCount"]) == (0, [], 0)
        assert self._aggregates([], having={"totalMinutesGt": 300})["rows"] == []

    def test_nested_objects(self):
        content = self.query_check(self.NESTED, variables={"groupBy": ["USER", "TASK", "PROJECT", "CLIENT"]})
        rows = content["data"]["private"]["timeEntryAggregates"]["rows"]
        assert rows[0] == {
            "user": {"id": self.gID(self.dev.pk)},
            "project": {"id": self.gID(self.projects[0].pk)},
            "contract": None,
            "task": {"id": self.gID(self.tasks[0].pk)},
            "client": {"id": self.gID(self.clients[0].pk)},
            "totalMinutes": 150,
        }
        content = self.query_check(self.NESTED, variables={"groupBy": ["CONTRACT"]})
        rows = content["data"]["private"]["timeEntryAggregates"]["rows"]
        assert [row["contract"] for row in rows] == [{"id": self.gID(contract.pk)} for contract in self.contracts]
        assert all(row["user"] is None and row["task"] is None for row in rows)

    def test_filters(self):
        ids = self.gID
        totals = self._totals_by_key
        assert totals("USER", filters={"users": [ids(self.des.pk)]}) == {ids(self.des.pk): 120}
        assert totals("USER", filters={"statuses": ["DONE", "DOING"]}) == {
            ids(self.dev.pk): 180,
            ids(self.des.pk): 120,
            ids(self.none.pk): 0,
        }
        assert totals("USER", filters={"departments": ["DESIGN"]}) == {ids(self.des.pk): 120}
        assert totals("CLIENT", filters={"clients": [ids(self.clients[1].pk)]}) == {ids(self.clients[1].pk): 30}
        assert totals("PROJECT", filters={"projects": [ids(self.projects[0].pk)]}) == {ids(self.projects[0].pk): 270}
        assert totals("PROJECT", filters={"project": ids(self.projects[1].pk)}) == {ids(self.projects[1].pk): 30}
        assert totals("CONTRACT", filters={"contract": ids(self.contracts[1].pk)}) == {ids(self.contracts[1].pk): 30}
        assert totals("TASK", filters={"task": {"pk": ids(self.tasks[1].pk)}}) == {ids(self.tasks[1].pk): 30}
        assert totals("DATE", filters={"weekdays": [6, 7]}) == {"2024-01-06": 0}
        assert totals("USER", filters={"isBillable": False}) == {ids(self.des.pk): 120}
        assert totals("DATE", filters={"duration": {"isNull": True}}) == {"2024-01-06": 0}
        assert totals("DATE", filters={"duration": {"gte": 90}}) == {"2024-01-02": 120, "2024-02-05": 90}
        assert totals("DATE", filters={"description": {"exact": ""}}) == {"2024-01-06": 0}
        # The date filter narrows the required range
        assert totals("MONTH", filters={"date": {"gte": "2024-02-01"}}) == {"2024-02-01": 90}
        # The totals follow the filters
        result = self._aggregates(["USER"], filters={"types": ["DEVELOPMENT"]})
        assert (result["totals"]["entryCount"], result["totals"]["totalMinutes"]) == (3, 90)

    def test_filters_on_time_entries(self):
        content = self.query_check(
            "query ($filters: TimeEntryFilter) { private { timeEntries(filters: $filters) { items { id } } } }",
            variables={"filters": {"departments": ["DEVELOPMENT"], "weekdays": [1], "isBillable": True}},
        )
        items = content["data"]["private"]["timeEntries"]["items"]
        assert {item["id"] for item in items} == {self.gID(self.entries[index].pk) for index in (0, 1, 4)}

        for filters in (
            {"task": {"pk": self.gID(self.tasks[1].pk)}},
            {"contract": self.gID(self.contracts[1].pk)},
            {"project": self.gID(self.projects[1].pk)},
        ):
            content = self.query_check(
                "query ($filters: TimeEntryFilter) { private { timeEntries(filters: $filters) { items { id } } } }",
                variables={"filters": filters},
            )
            items = content["data"]["private"]["timeEntries"]["items"]
            assert {item["id"] for item in items} == {self.gID(self.entries[index].pk) for index in (1, 5)}, filters

    def test_having(self):
        ids = self.gID
        result = self._aggregates(["USER"], having={"totalMinutesGt": 100})
        assert [row["userId"] for row in result["rows"]] == [ids(self.dev.pk), ids(self.des.pk)]
        # Counted after having; totals are before having
        assert (result["totalRows"], result["totals"]["totalMinutes"]) == (2, 300)
        assert self._totals_by_key("USER", having={"totalMinutesLt": 100}) == {ids(self.none.pk): 0}
        assert self._totals_by_key("USER", having={"entryCountGt": 2}) == {ids(self.dev.pk): 180}
        assert self._totals_by_key("USER", having={"totalMinutesGt": 100, "totalMinutesLt": 150}) == {
            ids(self.des.pk): 120,
        }

    def test_order(self):
        ids = self.gID

        def order(group_by, order):
            return [
                tuple(row[key] for key in ("userId", "month", "totalMinutes"))
                for row in self._aggregates(group_by, order=order)["rows"]
            ]

        assert order(["USER"], [{"field": "TOTAL_MINUTES", "direction": "ASC"}]) == [
            (ids(self.none.pk), None, 0),
            (ids(self.des.pk), None, 120),
            (ids(self.dev.pk), None, 180),
        ]
        assert order(["USER"], [{"field": "KEYS", "direction": "DESC"}]) == [
            (ids(self.none.pk), None, 0),
            (ids(self.des.pk), None, 120),
            (ids(self.dev.pk), None, 180),
        ]
        # Ties are ordered by the group keys
        assert order(["MONTH", "USER"], [{"field": "ENTRY_COUNT", "direction": "DESC"}]) == [
            (ids(self.dev.pk), "2024-01-01", 90),
            (ids(self.des.pk), "2024-01-01", 120),
            (ids(self.dev.pk), "2024-02-01", 90),
            (ids(self.none.pk), "2024-02-01", 0),
        ]
        assert order(["MONTH", "USER"], [{"field": "DAY_COUNT"}, {"field": "TOTAL_MINUTES", "direction": "DESC"}]) == [
            (ids(self.dev.pk), "2024-01-01", 90),
            (ids(self.dev.pk), "2024-02-01", 90),
            (ids(self.none.pk), "2024-02-01", 0),
            (ids(self.des.pk), "2024-01-01", 120),
        ]

    def test_pagination(self):
        all_rows = self._aggregates(["DATE"])["rows"]
        pages = [self._aggregates(["DATE"], pagination={"offset": offset, "limit": 2}) for offset in (0, 2, 4)]
        assert [(page["totalRows"], page["limit"], page["offset"]) for page in pages] == [(5, 2, 0), (5, 2, 2), (5, 2, 4)]
        assert [row for page in pages for row in page["rows"]] == all_rows
        assert self._aggregates(["DATE"], pagination={"offset": 1})["limit"] == 1000
        page = self._aggregates(["DATE"], pagination={"offset": 0, "limit": 10000})
        assert (page["limit"], len(page["rows"])) == (5000, 5)
        # Without group keys
        page = self._aggregates([], pagination={"offset": 1, "limit": 1})
        assert (page["totalRows"], page["rows"]) == (1, [])

    def test_negative_pagination_rejected(self):
        cases = [
            ({"offset": -1}, "Pagination offset can't be negative.", "pagination.offset"),
            ({"offset": 0, "limit": -2}, "Pagination limit can't be negative.", "pagination.limit"),
        ]
        for pagination, message, argument in cases:
            with self.assertLogs("strawberry.execution", level="DEBUG") as logs:
                content = self._aggregates(["DATE"], pagination=pagination, assert_errors=True)
            assert [(error["message"], error["extensions"]) for error in content["errors"]] == [
                (message, {"code": "invalid_argument", "argument": argument}),
            ]
            assert [(record.levelname, record.getMessage()) for record in logs.records] == [
                ("INFO", f"GraphQL argument rejected: {message}"),
            ]
            assert logs.records[0].exc_info is None

    def test_limit_zero_returns_only_counts(self):
        for group_by in (["DATE"], []):
            page = self._aggregates(group_by, pagination={"offset": 0, "limit": 0})
            assert (page["totalRows"] > 0, page["limit"], page["rows"]) == (True, 0, [])

    def test_date_range_limit(self):
        result = self._aggregates([], date_gte="2023-01-01", date_lte="2024-12-31")
        assert result["totals"]["entryCount"] == 7
        with self.assertLogs("strawberry.execution", level="DEBUG") as logs:
            content = self._aggregates([], date_gte="2023-01-01", date_lte="2025-01-01", assert_errors=True)
        assert content["data"] is None
        assert [(error["message"], error["extensions"]) for error in content["errors"]] == [
            ("Date range can be at most 731 days.", {"code": "limit_exceeded", "limit": "date_range"}),
        ]
        assert [(record.levelname, record.getMessage()) for record in logs.records] == [
            ("INFO", "GraphQL argument rejected: Date range can be at most 731 days."),
        ]

    def test_group_by_limits(self):
        content = self._aggregates(["USER", "PROJECT", "TASK", "DATE", "TYPE"], assert_errors=True)
        assert [(error["message"], error["extensions"]) for error in content["errors"]] == [
            ("groupBy can have at most 4 dimensions.", {"code": "limit_exceeded", "limit": "group_by"}),
        ]
        content = self._aggregates(["USER", "USER"], assert_errors=True)
        assert [error["message"] for error in content["errors"]] == ["groupBy can't repeat a dimension."]

    def test_query_count(self):
        """
        Totals, count and rows: three queries, whatever the number of groups
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as queries:
            self._aggregates(["USER", "DATE"])
        aggregate_queries = [q for q in queries.captured_queries if "track_timeentry" in q["sql"]]
        assert len(aggregate_queries) == 3

    def test_date_keys_are_dates(self):
        rows = self._aggregates(["WEEK", "WEEKDAY", "YEAR"])["rows"]
        for row in rows:
            week = datetime.date.fromisoformat(row["week"])
            assert week.isoweekday() == 1
            assert row["year"] == 2024
