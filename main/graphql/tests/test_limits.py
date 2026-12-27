import time
import typing

from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from graphql import get_introspection_query

from apps.api_token.factories import ApiTokenFactory
from apps.api_token.scopes import ApiTokenScope
from apps.user.factories import UserFactory
from main.graphql.limits import HEAVY_FIELDS, MAX_ALIASES, MAX_INTROSPECTION_DEPTH, MAX_QUERY_DEPTH, MAX_TOKENS
from main.graphql.schema import schema
from main.tests import TestCase


def fragment_chain(levels: int, leaf: str = "__typename") -> str:
    """
    `F0` spreads `F1` three times, `F1` spreads `F2` three times, ...: `3 ** levels` leaves once fully expanded.
    """
    fragments = [f"fragment F{i} on Query {{ ...F{i + 1} ...F{i + 1} ...F{i + 1} }}" for i in range(levels)]
    fragments.append(f"fragment F{levels} on Query {{ {leaf} }}")
    return "query Chain { ...F0 } " + " ".join(fragments)


class TestQueryLimits(TestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(UserFactory.create())

    def _errors(self, query: str, **kwargs) -> list[str]:
        response = self.client.post(
            "/graphql/",
            data={"query": query},
            content_type="application/json",
            **kwargs,
        )
        return [error["message"] for error in response.json().get("errors", [])]

    def test_alias_limit(self):
        def query(count: int) -> str:
            return "query { " + " ".join(f"a{i}: __typename" for i in range(count)) + " }"

        assert self._errors(query(MAX_ALIASES)) == []
        assert self._errors(query(MAX_ALIASES + 1)) == [f"{MAX_ALIASES + 1} aliases found. Allowed: {MAX_ALIASES}"]

    def test_depth_limit(self):
        def query(depth: int) -> str:
            # The depth limit is checked on the document only, so unknown fields are enough here
            return "query Deep { " + "a { " * depth + "b" + " }" * depth + " }"

        message = f"'Deep' exceeds maximum operation depth of {MAX_QUERY_DEPTH}"
        assert message not in self._errors(query(MAX_QUERY_DEPTH))
        assert message in self._errors(query(MAX_QUERY_DEPTH + 1))

    def test_depth_counts_fragments(self):
        def query(depth: int) -> str:
            return "query Deep { ...F } fragment F on Query { " + "a { " * depth + "b" + " }" * depth + " }"

        message = f"'Deep' exceeds maximum operation depth of {MAX_QUERY_DEPTH}"
        assert message not in self._errors(query(MAX_QUERY_DEPTH))
        assert message in self._errors(query(MAX_QUERY_DEPTH + 1))

    def test_aliases_counted_per_fragment_spread(self):
        fragment = "fragment F on PublicQuery { a1: id a2: id a3: id a4: id }"

        def query(spreads: int) -> str:
            # One unaliased `public` plus aliased ones, each spreading F (4 aliases)
            parents = ["public { ...F }", *(f"p{i}: public {{ ...F }}" for i in range(1, spreads))]
            return "query { " + " ".join(parents) + " } " + fragment

        assert self._errors(query(3)) == []  # 2 + 3 * 4 = 14
        assert self._errors(query(4)) == [f"19 aliases found. Allowed: {MAX_ALIASES}"]  # 3 + 4 * 4

    def test_fragment_chain_is_measured_in_linear_time(self):
        """
        Expanding a fragment chain is exponential; each fragment is measured once instead.
        """
        levels = 38  # Close to the token limit
        started = time.monotonic()
        assert self._errors(fragment_chain(levels)) == []
        aliased_errors = self._errors(fragment_chain(levels, leaf="a: __typename"))
        assert time.monotonic() - started < 2
        assert aliased_errors == [f"{3**levels} aliases found. Allowed: {MAX_ALIASES}"]

    def test_limit_errors_have_code(self):
        response = self.client.post(
            "/graphql/",
            data={"query": "query { " + " ".join(f"a{i}: __typename" for i in range(MAX_ALIASES + 1)) + " }"},
            content_type="application/json",
        )
        assert response.json()["errors"][0]["extensions"] == {"code": "limit_exceeded", "limit": "aliases"}

    def test_deepest_real_query_allowed(self):
        assert (
            self._errors(
                """
                query {
                  private {
                    myTimeEntries(date: "2024-01-01") {
                      task {
                        contract {
                          project {
                            projectClient {
                              createdBy {
                                id
                              }
                            }
                          }
                        }
                      }
                    }
                  }
                }
                """,
            )
            == []
        )

    def test_token_limit(self):
        def query(token_count: int) -> str:
            # `query { __typename ... }`: 3 tokens around the fields
            return "query { " + " ".join(["__typename"] * (token_count - 3)) + " }"

        assert self._errors(query(MAX_TOKENS)) == []
        errors = self._errors(query(MAX_TOKENS + 1))
        assert len(errors) == 1
        assert f"more than {MAX_TOKENS} tokens" in errors[0]

    def test_introspection_allowed(self):
        for query in [
            get_introspection_query(),
            get_introspection_query(
                descriptions=True,
                specified_by_url=True,
                directive_is_repeatable=True,
                schema_description=True,
                input_value_deprecation=True,
            ),
        ]:
            assert self._errors(query) == []

    def test_graphql_js_introspection_query_allowed(self):
        """
        graphql-js 16 `getIntrospectionQuery` with every option graphql-core supports (codegen, GraphiQL).
        """
        query = """
            query IntrospectionQuery {
              __schema {
                description queryType { name } mutationType { name } subscriptionType { name }
                types { ...FullType }
                directives { name description isRepeatable locations args(includeDeprecated: true) { ...InputValue } }
              }
            }
            fragment FullType on __Type {
              kind name description specifiedByURL
              fields(includeDeprecated: true) {
                name description args(includeDeprecated: true) { ...InputValue } type { ...TypeRef }
                isDeprecated deprecationReason
              }
              inputFields(includeDeprecated: true) { ...InputValue }
              interfaces { ...TypeRef }
              enumValues(includeDeprecated: true) { name description isDeprecated deprecationReason }
              possibleTypes { ...TypeRef }
            }
            fragment InputValue on __InputValue {
              name description type { ...TypeRef } defaultValue isDeprecated deprecationReason
            }
            fragment TypeRef on __Type {
              kind name ofType { kind name ofType { kind name ofType { kind name ofType { kind name ofType {
                kind name ofType { kind name ofType { kind name ofType { kind name ofType { kind name } } } }
              } } } } }
            }
        """
        assert self._errors(query) == []

    def test_nested_introspection_lists_rejected(self):
        query = "query { __schema { types { fields { type { fields { type { fields { name } } } } } } } }"
        assert self._errors(query) == ["Maximum introspection depth exceeded"]
        query = 'query { __type(name: "Query") { fields { type { fields { type { fields { name } } } } } } }'
        assert self._errors(query) == ["Maximum introspection depth exceeded"]
        # Two nested lists (as in the standard introspection query) are fine
        assert self._errors("query { __schema { types { fields { type { fields { name } } } } } }") == []

    def test_deep_introspection_rejected(self):
        def query(depth: int) -> str:
            # __type(1) > ofType ... > name
            return 'query { __type(name: "Query") { ' + "ofType { " * (depth - 1) + "name" + " }" * depth + " }"

        assert self._errors(query(MAX_INTROSPECTION_DEPTH)) == []
        assert self._errors(query(MAX_INTROSPECTION_DEPTH + 1)) == ["Maximum introspection depth exceeded"]

    def test_broken_fragments_rejected_by_validation(self):
        for query in [
            "query { ...A } fragment A on Query { ...B } fragment B on Query { ...A }",
            "query { ...Missing }",
        ]:
            errors = self._errors(query)
            assert errors, query
            assert not any("recursion" in message for message in errors), errors

    def test_deeply_nested_document_rejected_by_token_limit(self):
        depth = MAX_TOKENS // 3
        errors = self._errors("{" + "a {" * depth + "b" + "}" * depth + "}")
        assert errors == ["Syntax Error: Document contains more than 500 tokens. Parsing aborted."]

    def test_limits_apply_to_tokens(self):
        token = ApiTokenFactory.create()
        query = "query { " + " ".join(f"a{i}: __typename" for i in range(MAX_ALIASES + 1)) + " }"
        assert self._errors(query, HTTP_AUTHORIZATION=f"Bearer {token.secret}") == [
            f"{MAX_ALIASES + 1} aliases found. Allowed: {MAX_ALIASES}",
        ]


AGGREGATES = 'timeEntryAggregates(dateGte: "2024-01-01", dateLte: "2024-01-31", groupBy: [USER]) { totalRows }'
TIME_ENTRIES = "timeEntries { count }"
AVAILABILITIES = 'userAvailabilities(dateGte: "2024-01-01", dateLte: "2024-01-31") { userId }'
CHANGE_BATCH_ITEMS = "changeBatchItems { count }"
OCCUPANCY = "occupancy { users { days { occupancy } } }"


def repeated(field: str) -> str:
    return f"'{field}' is selected more than once. Allowed: once per operation"


class TestHeavyFieldLimit(TestCase):
    """
    Each HEAVY_FIELDS field runs at most once per operation.
    """

    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(UserFactory.create(is_superuser=True))

    def _post(self, query: str, **kwargs) -> dict:
        response = self.client.post("/graphql/", data={"query": query}, content_type="application/json", **kwargs)
        return response.json()

    def _errors(self, query: str, **kwargs) -> list[str]:
        return [error["message"] for error in self._post(query, **kwargs).get("errors", [])]

    def test_heavy_fields_exist_in_schema(self):
        graphql_schema = schema._schema
        for type_name, field_name in HEAVY_FIELDS:
            graphql_type = graphql_schema.get_type(type_name)
            assert graphql_type is not None, type_name
            assert field_name in getattr(graphql_type, "fields", {}), (type_name, field_name)

    def test_once_allowed(self):
        for field in [AGGREGATES, TIME_ENTRIES, AVAILABILITIES, CHANGE_BATCH_ITEMS]:
            assert self._errors(f"query {{ private {{ {field} }} }}") == [], field
        assert self._errors(f'query {{ private {{ dailyStandup(date: "2024-01-15") {{ {OCCUPANCY} }} }} }}') == []

    def test_repeated_via_aliases_rejected(self):
        for name, field in [
            ("timeEntryAggregates", AGGREGATES),
            ("timeEntries", TIME_ENTRIES),
            ("userAvailabilities", AVAILABILITIES),
            ("changeBatchItems", CHANGE_BATCH_ITEMS),
        ]:
            assert self._errors(f"query {{ private {{ {field} a: {field} }} }}") == [repeated(name)], name
            assert self._errors(f"query {{ private {{ a: {field} b: {field} }} }}") == [repeated(name)], name

    def test_repeated_via_fragment_spreads_rejected(self):
        fragment = f"fragment F on PrivateQuery {{ {AGGREGATES} }}"
        assert self._errors(f"query {{ private {{ ...F }} p: private {{ ...F }} }} {fragment}") == [
            repeated("timeEntryAggregates"),
        ]
        aliased = f"fragment F on PrivateQuery {{ a: {AGGREGATES} }}"
        assert self._errors(f"query {{ private {{ {AGGREGATES} ...F }} }} {aliased}") == [
            repeated("timeEntryAggregates"),
        ]

    def test_repeated_via_inline_fragments_rejected(self):
        assert self._errors(f"query {{ private {{ {AGGREGATES} ... on PrivateQuery {{ a: {AGGREGATES} }} }} }}") == [
            repeated("timeEntryAggregates"),
        ]
        assert self._errors(f"query {{ private {{ ... {{ a: {AGGREGATES} }} ... {{ b: {AGGREGATES} }} }} }}") == [
            repeated("timeEntryAggregates"),
        ]

    def test_repeated_under_repeated_parents_rejected(self):
        assert self._errors(f"query {{ private {{ {AGGREGATES} }} p: private {{ {AGGREGATES} }} }}") == [
            repeated("timeEntryAggregates"),
        ]
        assert self._errors(
            f'query {{ private {{ dailyStandup(date: "2024-01-15") {{ {OCCUPANCY} }}'
            f' d: dailyStandup(date: "2024-01-16") {{ {OCCUPANCY} }} }} }}',
        ) == [repeated("occupancy")]

    def test_merged_selections_count_once(self):
        """
        Selections with the same response path merge into one execution.
        """

        def aggregate_queries(query: str) -> int:
            with CaptureQueriesContext(connection) as queries:
                assert self._errors(query) == []
            return len([query for query in queries.captured_queries if "track_timeentry" in query["sql"]])

        once = aggregate_queries(f"query {{ private {{ {AGGREGATES} }} }}")
        assert once > 0
        fragment = f"fragment F on PrivateQuery {{ {AGGREGATES} }}"
        for query in [
            f"query {{ private {{ {AGGREGATES} }} private {{ {AGGREGATES} }} }}",
            f"query {{ private {{ ...F ...F }} }} {fragment}",
            f"query {{ private {{ {AGGREGATES} ... on PrivateQuery {{ {AGGREGATES} }} }} }}",
        ]:
            assert aggregate_queries(query) == once, query

    def test_different_heavy_fields_allowed(self):
        assert (
            self._errors(
                f"query {{ private {{ {AVAILABILITIES} events {{ count }} {AGGREGATES}"
                f" {TIME_ENTRIES} {CHANGE_BATCH_ITEMS} }} }}",
            )
            == []
        )

    def test_same_name_on_other_type_not_counted(self):
        """
        `DailyStandUpOccupancyUserDayType.occupancy` is a number per user and day, not the heavy
        `DailyStandUpType.occupancy`.
        """
        assert (
            self._errors(
                'query { private { dailyStandup(date: "2024-01-15") {'
                " occupancy { users { days { occupancy a: occupancy } } } } } }",
            )
            == []
        )

    def test_repeated_in_one_operation_only(self):
        document = f"query A {{ private {{ {AGGREGATES} }} }} query B {{ private {{ {AGGREGATES} }} }}"
        response = self.client.post(
            "/graphql/",
            data={"query": document, "operationName": "A"},
            content_type="application/json",
        )
        assert "errors" not in response.json()

    def test_error_has_code(self):
        errors = self._post(f"query {{ private {{ a: {AGGREGATES} b: {AGGREGATES} }} }}")["errors"]
        assert [error["extensions"] for error in errors] == [{"code": "limit_exceeded", "limit": "heavy_fields"}]

    def test_aliased_aggregates_rejected_before_execution(self):
        """
        15 aliases (the alias limit) of a 5000-row `timeEntryAggregates` from a token of a user who can view all
        time entries.
        """
        user = UserFactory.create()
        user.user_permissions.add(Permission.objects.get(codename="view_all_time_entries"))
        token = ApiTokenFactory.create(user=user, scopes=[ApiTokenScope.TIME_ENTRY_READ.value])
        field = "timeEntryAggregates(dateGte: $gte, dateLte: $lte, groupBy: $by, pagination: $page) { ...R }"
        query = (
            "query ($gte: Date!, $lte: Date!, $by: [TimeEntryAggregateGroupByEnum!]!, $page: OffsetPaginationInput)"
            " { private { " + " ".join(f"a{i}: {field}" for i in range(MAX_ALIASES)) + " } }"
            " fragment R on TimeEntryAggregateListType { rows { userId date totalMinutes } }"
        )
        variables = {
            "gte": "2023-01-01",
            "lte": "2024-12-31",
            "by": ["USER", "DATE"],
            "page": {"offset": 0, "limit": 5000},
        }
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(
                "/graphql/",
                data={"query": query, "variables": variables},
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token.secret}",
            )
        errors = [error["message"] for error in response.json()["errors"]]
        assert errors == [repeated("timeEntryAggregates")]
        assert [query for query in queries.captured_queries if "track_timeentry" in query["sql"]] == []

    def test_fragment_chain_is_measured_in_linear_time(self):
        levels = 34  # Close to the token limit
        fragments = [f"fragment F{i} on PrivateQuery {{ ...F{i + 1} ...F{i + 1} ...F{i + 1} }}" for i in range(levels)]
        fragments.append(f"fragment F{levels} on PrivateQuery {{ {TIME_ENTRIES} }}")
        chain = " ".join(fragments)
        started = time.monotonic()
        assert self._errors("query { private { ...F0 } } " + chain) == []
        errors = self._errors("query { private { ...F0 } p: private { ...F0 } } " + chain)
        assert time.monotonic() - started < 2
        assert errors == [repeated("timeEntries")]
