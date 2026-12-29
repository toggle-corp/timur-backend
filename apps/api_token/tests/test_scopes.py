import datetime
import typing

from django.contrib.auth.models import Permission
from django.utils import timezone

from apps.api_token.factories import ApiTokenFactory
from apps.api_token.models import ApiToken
from apps.api_token.scopes import ApiTokenScope, with_implied_scopes
from apps.journal.models import Journal
from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import TimeEntry
from apps.user.factories import UserFactory
from apps.user.models import User
from main.tests import TestCase

S = ApiTokenScope


class ScopeTestCase(TestCase):
    @classmethod
    @typing.override
    def setUpClass(cls):
        super().setUpClass()
        cls.user = UserFactory.create()
        ur_kwargs = dict(created_by=cls.user, modified_by=cls.user)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        contract = ContractFactory.create(project=project, **ur_kwargs)
        cls.task = TaskFactory.create(contract=contract, **ur_kwargs)
        cls.date = datetime.date(2024, 1, 10)
        cls.time_entry = TimeEntryFactory.create(user=cls.user, task=cls.task, date=cls.date)

    def token_query(
        self,
        query: str,
        scopes: list[ApiTokenScope],
        variables: dict | None = None,
    ) -> dict:
        token = ApiTokenFactory.create(user=self.user, scopes=[scope.value for scope in scopes])
        response = self.client.post(
            "/graphql/",
            data={"query": query, "variables": variables},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token.secret}",
        )
        assert response.status_code == 200, response.content
        return response.json()

    @staticmethod
    def error_messages(content: dict) -> set[str]:
        return {error["message"] for error in content.get("errors", [])}

    def _time_entry_variables(self):
        return {
            "data": {
                "clientId": "scope-test",
                "task": self.gID(self.task.pk),
                "date": self.date.isoformat(),
                "type": self.genum(TimeEntry.Type.DEVELOPMENT),
                "status": self.genum(TimeEntry.Status.TODO),
            },
        }


class TestQueryScopes(ScopeTestCase):
    ALL_PROJECTS = """
        query {
          private {
            allProjects {
              id
              name
            }
          }
        }
    """

    MY_TIME_ENTRIES = """
        query ($date: Date!) {
          private {
            myTimeEntries(date: $date) {
              id
              task {
                id
                contract {
                  id
                  project {
                    id
                  }
                }
              }
              user {
                id
              }
            }
          }
        }
    """

    def test_root_field_with_scope(self):
        content = self.token_query(self.ALL_PROJECTS, [S.PROJECT_READ])
        assert "errors" not in content, content
        assert len(content["data"]["private"]["allProjects"]) == 1

    def test_root_field_missing_scope(self):
        content = self.token_query(self.ALL_PROJECTS, [S.MY_TIME_ENTRY_READ, S.USER_READ])
        assert self.error_messages(content) == {"missing scope: project:read"}
        assert content["data"] is None

    def test_write_scope_grants_read(self):
        """
        Creation stores `x:read` with every `x:write`. The check also treats write as read for tokens stored without it.
        """
        content = self.token_query(
            """
            query ($date: Date!) {
              private {
                myTimeEntries(date: $date) {
                  id
                }
              }
            }
            """,
            [S.MY_TIME_ENTRY_WRITE],
            variables={"date": self.date.isoformat()},
        )
        assert "errors" not in content, content
        assert content["data"]["private"]["myTimeEntries"][0]["id"] == self.gID(self.time_entry.pk)

    def test_nested_fields_need_their_own_scope(self):
        variables = {"date": self.date.isoformat()}
        content = self.token_query(self.MY_TIME_ENTRIES, [S.MY_TIME_ENTRY_READ, S.USER_READ], variables=variables)
        assert self.error_messages(content) == {"missing scope: project:read"}
        assert [error["path"] for error in content["errors"]] == [["private", "myTimeEntries", 0, "task"]]

        content = self.token_query(self.MY_TIME_ENTRIES, [S.MY_TIME_ENTRY_READ, S.PROJECT_READ], variables=variables)
        assert self.error_messages(content) == {"missing scope: user:read"}

        content = self.token_query(
            self.MY_TIME_ENTRIES,
            [S.MY_TIME_ENTRY_READ, S.PROJECT_READ, S.USER_READ],
            variables=variables,
        )
        assert "errors" not in content, content
        entry = content["data"]["private"]["myTimeEntries"][0]
        assert entry["id"] == self.gID(self.time_entry.pk)

    def test_nested_scope_through_paginated_list(self):
        content = self.token_query(
            """
            query {
              private {
                projects {
                  count
                  items {
                    id
                    createdBy {
                      id
                    }
                  }
                }
              }
            }
            """,
            [S.PROJECT_READ],
        )
        assert self.error_messages(content) == {"missing scope: user:read"}

    def test_field_with_multiple_scopes(self):
        query = """
            query {
              private {
                dailySummary(dateGte: "2024-01-01", dateLte: "2024-01-02") {
                  id
                  totalMinutes
                  leaveType
                }
              }
            }
        """
        content = self.token_query(query, [S.MY_TIME_ENTRY_READ])
        assert self.error_messages(content) == {"missing scope: journal:read"}
        content = self.token_query(query, [S.MY_TIME_ENTRY_READ, S.JOURNAL_READ])
        assert "errors" not in content, content

    def test_public_and_enums_need_no_scope(self):
        content = self.token_query(
            """
            query {
              public {
                me {
                  id
                  email
                }
              }
              enums {
                TimeEntryStatus {
                  key
                  label
                }
              }
            }
            """,
            [S.EVENT_READ],
        )
        assert "errors" not in content, content
        assert content["data"]["public"]["me"]["id"] == self.gID(self.user.pk)

    def test_typename_and_private_id_need_no_scope(self):
        content = self.token_query("query { __typename private { __typename id } }", [S.EVENT_READ])
        assert "errors" not in content, content

    def test_session_requests_have_no_scope_checks(self):
        self.force_login(self.user)
        content = self.query_check(self.MY_TIME_ENTRIES, variables={"date": self.date.isoformat()})
        assert content["data"]["private"]["myTimeEntries"][0]["user"]["id"] == self.gID(self.user.pk)


class TestMutationScopes(ScopeTestCase):
    CREATE_TIME_ENTRY = """
        mutation ($data: TimeEntryCreateInput!) {
          private {
            createTimeEntry(data: $data) {
              ok
              errors
            }
          }
        }
    """

    UPDATE_JOURNAL = """
        mutation ($date: Date!, $data: JournalUpdateInput!) {
          private {
            updateJournal(date: $date, data: $data) {
              ok
              errors
            }
          }
        }
    """

    def test_mutation_missing_write_scope_does_not_run(self):
        count = TimeEntry.objects.count()
        content = self.token_query(self.CREATE_TIME_ENTRY, [S.MY_TIME_ENTRY_READ], variables=self._time_entry_variables())
        assert self.error_messages(content) == {"missing scope: my_time_entry:write"}
        assert TimeEntry.objects.count() == count

    def test_mutation_with_write_scope(self):
        count = TimeEntry.objects.count()
        content = self.token_query(self.CREATE_TIME_ENTRY, [S.MY_TIME_ENTRY_WRITE], variables=self._time_entry_variables())
        assert "errors" not in content, content
        assert content["data"]["private"]["createTimeEntry"]["ok"] is True
        assert TimeEntry.objects.count() == count + 1

    def test_mutation_result_readable_with_write_scope(self):
        query = """
            mutation ($data: TimeEntryCreateInput!) {
              private {
                createTimeEntry(data: $data) {
                  ok
                  result {
                    id
                  }
                }
              }
            }
        """
        content = self.token_query(query, [S.MY_TIME_ENTRY_WRITE], variables=self._time_entry_variables())
        assert "errors" not in content, content
        assert content["data"]["private"]["createTimeEntry"]["result"]["id"]

    def test_journal_write_scope(self):
        variables = {"date": "2024-01-11", "data": {"journalText": "Hello"}}
        content = self.token_query(self.UPDATE_JOURNAL, [S.JOURNAL_READ], variables=variables)
        assert self.error_messages(content) == {"missing scope: journal:write"}
        assert not Journal.objects.filter(user=self.user, date="2024-01-11").exists()

        content = self.token_query(self.UPDATE_JOURNAL, [S.JOURNAL_WRITE], variables=variables)
        assert "errors" not in content, content
        assert Journal.objects.get(user=self.user, date="2024-01-11").journal_text == "Hello"


class TestTokenManagementIsSessionOnly(ScopeTestCase):
    ALL_SCOPES: typing.ClassVar = list(ApiTokenScope)

    def test_my_api_tokens_denied(self):
        content = self.token_query("query { private { myApiTokens { id } } }", self.ALL_SCOPES)
        assert content["data"] is None
        assert len(content["errors"]) == 1

    def test_create_api_token_denied(self):
        count = ApiToken.objects.count()
        content = self.token_query(
            """
            mutation ($data: ApiTokenCreateInput!) {
              private {
                createApiToken(data: $data) {
                  ok
                }
              }
            }
            """,
            self.ALL_SCOPES,
            variables={
                "data": {
                    "name": "from token",
                    "scopes": ["MY_TIME_ENTRY_READ"],
                    "expiresAt": (timezone.now() + datetime.timedelta(days=30)).isoformat(),
                },
            },
        )
        assert content["data"] is None
        # Only the token used for the request
        assert ApiToken.objects.count() == count + 1

    def test_revoke_api_token_denied(self):
        other = ApiTokenFactory.create(user=self.user)
        content = self.token_query(
            "mutation ($id: ID!) { private { revokeApiToken(id: $id) { ok } } }",
            self.ALL_SCOPES,
            variables={"id": self.gID(other.pk)},
        )
        assert content["data"] is None
        other.refresh_from_db()
        assert other.revoked_at is None


class TestScalarFieldsFromOtherResources(ScopeTestCase):
    """
    Scalar/enum fields that expose another resource's data carry their own field tag.
    """

    def assert_field_scope(self, query: str, granted: list[ApiTokenScope], needed: ApiTokenScope):
        content = self.token_query(query, granted)
        assert self.error_messages(content) == {f"missing scope: {needed.value}"}, content
        content = self.token_query(query, [*granted, needed])
        assert "errors" not in content, content

    def test_user_leave_and_wfh_today_need_journal_read(self):
        for field in ["leaveToday", "workFromHomeToday"]:
            self.assert_field_scope(
                f"query {{ private {{ users {{ items {{ id {field} }} }} }} }}",
                [S.USER_READ],
                S.JOURNAL_READ,
            )

    def test_me_leave_and_wfh_today_need_journal_read(self):
        for field in ["leaveToday", "workFromHomeToday"]:
            self.assert_field_scope(f"query {{ public {{ me {{ id {field} }} }} }}", [], S.JOURNAL_READ)

    def test_me_last_working_date_needs_journal_and_event_read(self):
        query = "query { public { me { id myLastWorkingDate } } }"
        content = self.token_query(query, [])
        assert self.error_messages(content) == {"missing scope: event:read, journal:read"}, content
        content = self.token_query(query, [S.JOURNAL_READ])
        assert self.error_messages(content) == {"missing scope: event:read"}, content
        # NOTE: The resolver itself fails in async context (sync ORM call), so only scope errors are checked here
        content = self.token_query(query, [S.JOURNAL_READ, S.EVENT_READ])
        assert not any(message.startswith("missing scope") for message in self.error_messages(content)), content


class TestTimeEntriesScope(ScopeTestCase):
    TIME_ENTRIES = "query { private { timeEntries { count items { id } } } }"

    @typing.override
    def setUp(self):
        super().setUp()
        self.user.user_permissions.add(Permission.objects.get(codename="manage_all_time_entries"))

    def test_needs_time_entry_read(self):
        content = self.token_query(self.TIME_ENTRIES, [S.MY_TIME_ENTRY_READ])
        assert self.error_messages(content) == {"missing scope: time_entry:read"}
        for scopes in ([S.TIME_ENTRY_READ], [S.TIME_ENTRY_WRITE]):
            content = self.token_query(self.TIME_ENTRIES, scopes)
            assert "errors" not in content, (scopes, content)
            assert content["data"]["private"]["timeEntries"] == {
                "count": 1,
                "items": [{"id": self.gID(self.time_entry.pk)}],
            }

    def test_does_not_grant_own_time_entry_write(self):
        count = TimeEntry.objects.count()
        for scopes in ([S.TIME_ENTRY_READ], [S.TIME_ENTRY_WRITE]):
            content = self.token_query(
                TestMutationScopes.CREATE_TIME_ENTRY,
                scopes,
                variables=self._time_entry_variables(),
            )
            assert self.error_messages(content) == {"missing scope: my_time_entry:write"}, (scopes, content)
        assert TimeEntry.objects.count() == count

    def test_needs_permission(self):
        self.user.user_permissions.clear()
        content = self.token_query(self.TIME_ENTRIES, [S.TIME_ENTRY_READ])
        assert content["data"] is None
        assert self.error_messages(content) == {"Only users who can manage all time entries can access this"}


class TestTimeEntryAggregatesScope(ScopeTestCase):
    QUERY = """
        query ($groupBy: [TimeEntryAggregateGroupByEnum!]!, $filters: TimeEntryFilter) {
          private {
            timeEntryAggregates(dateGte: "2024-01-01", dateLte: "2024-01-31", groupBy: $groupBy, filters: $filters) {
              totalRows
              rows {
                userId
                taskId
                totalMinutes
              }
            }
          }
        }
    """

    @typing.override
    def setUp(self):
        super().setUp()
        self.user.user_permissions.add(Permission.objects.get(codename="manage_all_time_entries"))
        User.objects.filter(pk=self.user.pk).update(department=User.Department.DEVELOPMENT)

    def _query(self, scopes: list[ApiTokenScope], group_by: list[str], filters: dict | None = None) -> dict:
        return self.token_query(self.QUERY, scopes, variables={"groupBy": group_by, "filters": filters})

    def test_needs_time_entry_read(self):
        content = self._query([S.MY_TIME_ENTRY_READ], ["USER", "TASK", "DATE"])
        assert self.error_messages(content) == {"missing scope: time_entry:read"}
        for scopes in ([S.TIME_ENTRY_READ], [S.TIME_ENTRY_WRITE]):
            content = self._query(scopes, ["USER", "TASK", "DATE"])
            assert "errors" not in content, (scopes, content)
            assert content["data"]["private"]["timeEntryAggregates"]["totalRows"] == 1

    def test_needs_permission(self):
        self.user.user_permissions.clear()
        content = self._query([S.TIME_ENTRY_READ], ["USER"])
        assert content["data"] is None
        assert self.error_messages(content) == {"Only users who can view or manage all time entries can access this"}

    def test_group_by_other_resources_needs_their_scope(self):
        for group_by, scope in (
            ("DEPARTMENT", S.USER_READ),
            ("PROJECT", S.PROJECT_READ),
            ("CONTRACT", S.PROJECT_READ),
            ("CLIENT", S.PROJECT_READ),
        ):
            content = self._query([S.TIME_ENTRY_READ], ["USER", group_by])
            assert self.error_messages(content) == {f"missing scope: {scope.value}"}, group_by
            assert content["data"] is None
            content = self._query([S.TIME_ENTRY_READ, scope], ["USER", group_by])
            assert "errors" not in content, (group_by, content)

    TIME_ENTRIES = "query ($filters: TimeEntryFilter) { private { timeEntries(filters: $filters) { count } } }"

    def _other_resource_filters(self) -> list[tuple[dict, ApiTokenScope]]:
        contract = self.task.contract
        project = contract.project
        return [
            ({"departments": ["DEVELOPMENT"]}, S.USER_READ),
            ({"clients": [self.gID(project.project_client_id)]}, S.PROJECT_READ),
            ({"project": self.gID(project.pk)}, S.PROJECT_READ),
            ({"projects": [self.gID(project.pk)]}, S.PROJECT_READ),
            ({"contract": self.gID(contract.pk)}, S.PROJECT_READ),
            ({"contracts": [self.gID(contract.pk)]}, S.PROJECT_READ),
            ({"tasks": [self.gID(self.task.pk)]}, S.PROJECT_READ),
            ({"task": {"pk": self.gID(self.task.pk)}}, S.PROJECT_READ),
        ]

    def test_filters_on_other_resources_need_their_scope(self):
        for filters, scope in self._other_resource_filters():
            content = self._query([S.TIME_ENTRY_READ], ["USER"], filters)
            assert self.error_messages(content) == {f"missing scope: {scope.value}"}, filters
            assert content["data"] is None
            content = self._query([S.TIME_ENTRY_READ, scope], ["USER"], filters)
            assert "errors" not in content, (filters, content)
            assert content["data"]["private"]["timeEntryAggregates"]["totalRows"] == 1, filters

    def test_filters_on_other_resources_need_their_scope_on_time_entries(self):
        for filters, scope in self._other_resource_filters():
            content = self.token_query(self.TIME_ENTRIES, [S.TIME_ENTRY_READ], variables={"filters": filters})
            assert self.error_messages(content) == {f"missing scope: {scope.value}"}, filters
            content = self.token_query(self.TIME_ENTRIES, [S.TIME_ENTRY_READ, scope], variables={"filters": filters})
            assert "errors" not in content, (filters, content)
            assert content["data"]["private"]["timeEntries"]["count"] == 1, filters

    def test_keys_and_objects_of_other_resources_need_their_scope(self):
        for field, scope in (
            ("department", S.USER_READ),
            ("projectId", S.PROJECT_READ),
            ("contractId", S.PROJECT_READ),
            ("clientId", S.PROJECT_READ),
            ("user { id }", S.USER_READ),
            ("project { id }", S.PROJECT_READ),
            ("task { id }", S.PROJECT_READ),
            ("client { id }", S.PROJECT_READ),
        ):
            query = (
                'query { private { timeEntryAggregates(dateGte: "2024-01-01", dateLte: "2024-01-31", groupBy: [USER])'
                f" {{ totals {{ {field} }} }} }} }}"
            )
            content = self.token_query(query, [S.TIME_ENTRY_READ])
            assert self.error_messages(content) == {f"missing scope: {scope.value}"}, field
            content = self.token_query(query, [S.TIME_ENTRY_READ, scope])
            assert "errors" not in content, (field, content)

    def test_session_requests_have_no_scope_checks(self):
        self.force_login(self.user)
        content = self.query_check(self.QUERY, variables={"groupBy": ["USER", "PROJECT", "DEPARTMENT", "CLIENT"]})
        assert content["data"]["private"]["timeEntryAggregates"]["totalRows"] == 1
        for filters, _ in self._other_resource_filters():
            content = self.query_check(self.QUERY, variables={"groupBy": ["USER"], "filters": filters})
            assert content["data"]["private"]["timeEntryAggregates"]["totalRows"] == 1, filters
            content = self.query_check(self.TIME_ENTRIES, variables={"filters": filters})
            assert content["data"]["private"]["timeEntries"]["count"] == 1, filters


class TestUserAvailabilitiesScope(ScopeTestCase):
    QUERY = """
        query {
          private {
            userAvailabilities(dateGte: "2024-01-01", dateLte: "2024-01-31") {
              userId
              date
              leaveType
            }
          }
        }
    """

    @typing.override
    def setUp(self):
        super().setUp()
        self.user.user_permissions.add(Permission.objects.get(codename="manage_all_time_entries"))
        Journal.objects.create(user=self.user, date=self.date, leave_type=Journal.LeaveType.FULL)

    def test_needs_leave_read(self):
        for scopes in ([S.JOURNAL_READ, S.USER_READ], [S.TIME_ENTRY_WRITE, S.CHANGE_AUDIT_READ]):
            content = self.token_query(self.QUERY, scopes)
            assert self.error_messages(content) == {"missing scope: leave:read"}, scopes
        content = self.token_query(self.QUERY, [S.LEAVE_READ])
        assert "errors" not in content, content
        assert content["data"]["private"]["userAvailabilities"] == [
            {"userId": self.gID(self.user.pk), "date": self.date.isoformat(), "leaveType": "FULL"},
        ]

    def test_user_needs_user_read(self):
        query = 'query { private { userAvailabilities(dateGte: "2024-01-01", dateLte: "2024-01-31") { user { id } } } }'
        content = self.token_query(query, [S.LEAVE_READ])
        assert self.error_messages(content) == {"missing scope: user:read"}
        content = self.token_query(query, [S.LEAVE_READ, S.USER_READ])
        assert "errors" not in content, content

    def test_needs_permission(self):
        self.user.user_permissions.clear()
        content = self.token_query(self.QUERY, [S.LEAVE_READ])
        assert content["data"] is None
        assert self.error_messages(content) == {"Only users who can view or manage all time entries can access this"}

    def test_not_added_to_existing_scopes(self):
        assert "leave:read" not in with_implied_scopes(scope.value for scope in S if scope != S.LEAVE_READ)


class TestImpliedScopes(TestCase):
    def test_write_implies_read(self):
        assert with_implied_scopes(["journal:write", "event:read"]) == {"journal:write", "journal:read", "event:read"}

    def test_time_entry_scopes_imply_my_time_entry_read(self):
        assert with_implied_scopes(["my_time_entry:write"]) == {"my_time_entry:write", "my_time_entry:read"}
        assert with_implied_scopes(["time_entry:read"]) == {"time_entry:read", "my_time_entry:read"}
        assert with_implied_scopes(["time_entry:write"]) == {
            "time_entry:write",
            "time_entry:read",
            "my_time_entry:read",
        }

    def test_task_and_contract_write_imply_project_read(self):
        assert with_implied_scopes(["task:write"]) == {"task:write", "project:read"}
        assert with_implied_scopes(["contract:write"]) == {"contract:write", "project:read", "context:read"}
        assert with_implied_scopes(["project:write"]) == {"project:write", "project:read", "context:read"}
        assert with_implied_scopes(["change_audit:read"]) == {"change_audit:read"}


class TestSessionOnlyFields(ScopeTestCase):
    def test_standup_not_available_to_tokens(self):
        content = self.token_query(
            'query { private { dailyStandup(date: "2024-01-10") { id } } }',
            list(ApiTokenScope),
        )
        assert content["data"] is None
        assert self.error_messages(content) == {"PrivateQuery.dailyStandup is not available to API tokens"}

    def test_login_expire_not_available_to_tokens(self):
        content = self.token_query("query { public { me { id loginExpire } } }", list(ApiTokenScope))
        assert self.error_messages(content) == {"UserMeType.loginExpire is not available to API tokens"}

    def test_logout_not_available_to_tokens(self):
        self.force_login(self.user)
        session_key = self.client.session.session_key
        content = self.token_query("mutation { public { logout { ok } } }", list(ApiTokenScope))
        assert self.error_messages(content) == {"PublicMutation.logout is not available to API tokens"}
        # The session sent along with the token is untouched
        assert self.client.session.session_key == session_key
        assert self.query_check("query { public { me { id } } }")["data"]["public"]["me"]["id"] == self.gID(self.user.pk)

    def test_login_not_available_to_tokens(self):
        content = self.token_query(
            "mutation ($data: LoginInput!) { public { login(data: $data) { ok } } }",
            list(ApiTokenScope),
            variables={"data": {"email": self.user.email, "password": "wrong"}},
        )
        assert self.error_messages(content) == {"PublicMutation.login is not available to API tokens"}


class TestScopeDenialLogging(ScopeTestCase):
    def test_denials_logged_at_info_without_traceback(self):
        with self.assertLogs("strawberry.execution", level="DEBUG") as logs:
            content = self.token_query(TestQueryScopes.ALL_PROJECTS, [S.MY_TIME_ENTRY_READ])
            self.token_query("query { private { myApiTokens { id } } }", list(ApiTokenScope))
        assert self.error_messages(content) == {"missing scope: project:read"}
        assert [(record.levelname, record.getMessage()) for record in logs.records] == [
            ("INFO", "API token scope denial: missing scope: project:read"),
            ("INFO", "API token scope denial: PrivateQuery.myApiTokens is not available to API tokens"),
        ]
        assert all(record.exc_info is None for record in logs.records)

    def test_other_errors_still_logged_at_error(self):
        self.force_login(self.user)
        with self.assertLogs("strawberry.execution", level="DEBUG") as logs:
            self.query_check(
                'query { private { dailySummary(dateGte: "2020-01-01", dateLte: "2024-01-01") { id } } }',
                assert_errors=True,
            )
        assert [record.levelname for record in logs.records] == ["ERROR"]
