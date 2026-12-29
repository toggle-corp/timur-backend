import datetime

from django.contrib.auth.models import Permission
from django.utils import timezone

from apps.api_token.factories import ApiTokenFactory
from apps.api_token.scopes import API_TOKEN_SCOPE_PERMISSIONS, ApiTokenScope
from apps.track.permissions import CHANGE_BATCH_PERMS, TIME_ENTRY_READ_PERMS
from apps.user.factories import UserFactory
from apps.user.models import User
from main.tests import TestCase


class TestMyApiTokens(TestCase):
    class Query:
        MY_API_TOKENS = """
            query MyApiTokens {
              private {
                myApiTokens {
                  id
                  name
                  prefix
                  status
                }
              }
            }
        """
        SCOPE_ENUM = """
            query Enums {
              enums {
                ApiTokenScopes {
                  key
                  label
                  description
                  resource
                  action
                  resourceLabel
                  resourceDescription
                }
              }
            }
        """

    def test_lists_active_and_recently_expired_or_revoked(self):
        user = UserFactory.create()
        now = timezone.now()
        active = ApiTokenFactory.create(user=user)
        expired = ApiTokenFactory.create(user=user, expires_at=now - datetime.timedelta(days=29))
        recently_revoked = ApiTokenFactory.create(user=user, revoked_at=now - datetime.timedelta(days=29))
        expired_long_ago_revoked_today = ApiTokenFactory.create(
            user=user,
            expires_at=now - datetime.timedelta(days=40),
            revoked_at=now,
        )
        # Hidden
        ApiTokenFactory.create(user=user, expires_at=now - datetime.timedelta(days=31))
        ApiTokenFactory.create(
            user=user,
            expires_at=now - datetime.timedelta(days=5),
            revoked_at=now - datetime.timedelta(days=31),
        )
        ApiTokenFactory.create(user=user, revoked_at=now - datetime.timedelta(days=31))
        ApiTokenFactory.create()  # other user

        self.force_login(user)
        tokens = self.query_check(self.Query.MY_API_TOKENS)["data"]["private"]["myApiTokens"]
        assert {(t["id"], t["status"]) for t in tokens} == {
            (self.gID(active.pk), "ACTIVE"),
            (self.gID(expired.pk), "EXPIRED"),
            (self.gID(recently_revoked.pk), "REVOKED"),
            (self.gID(expired_long_ago_revoked_today.pk), "REVOKED"),
        }

    def test_scope_enum_has_label_and_description(self):
        items = self.query_check(self.Query.SCOPE_ENUM)["data"]["enums"]["ApiTokenScopes"]
        keys = [item["key"] for item in items]
        assert keys == [
            "MY_TIME_ENTRY_READ",
            "MY_TIME_ENTRY_WRITE",
            "JOURNAL_READ",
            "JOURNAL_WRITE",
            "PROJECT_READ",
            "PROJECT_WRITE",
            "TASK_WRITE",
            "CONTRACT_WRITE",
            "DEADLINE_WRITE",
            "USER_READ",
            "EVENT_READ",
            "EVENT_WRITE",
            "QUOTE_READ",
            "QUOTE_WRITE",
            "TIME_ENTRY_READ",
            "TIME_ENTRY_WRITE",
            "CHANGE_AUDIT_READ",
            "LEAVE_READ",
            "CONTEXT_READ",
            "PEOPLE_CONTEXT_READ",
        ]
        assert all(item["label"] and item["description"] and item["resourceDescription"] for item in items)
        resources = {item["key"]: (item["resource"], item["action"], item["resourceLabel"]) for item in items}
        assert resources == {
            "MY_TIME_ENTRY_READ": ("my_time_entry", "read", "Your time entries"),
            "MY_TIME_ENTRY_WRITE": ("my_time_entry", "write", "Your time entries"),
            "JOURNAL_READ": ("journal", "read", "Journal (incl. leave & WFH)"),
            "JOURNAL_WRITE": ("journal", "write", "Journal (incl. leave & WFH)"),
            "PROJECT_READ": ("project", "read", "Projects"),
            "PROJECT_WRITE": ("project", "write", "Projects"),
            "TASK_WRITE": ("task", "write", "Tasks"),
            "CONTRACT_WRITE": ("contract", "write", "Contracts"),
            "DEADLINE_WRITE": ("deadline", "write", "Deadlines"),
            "USER_READ": ("user", "read", "Users"),
            "EVENT_READ": ("event", "read", "Events"),
            "EVENT_WRITE": ("event", "write", "Events"),
            "QUOTE_READ": ("quote", "read", "Quotes"),
            "QUOTE_WRITE": ("quote", "write", "Quotes"),
            "TIME_ENTRY_READ": ("time_entry", "read", "All users' time entries"),
            "TIME_ENTRY_WRITE": ("time_entry", "write", "All users' time entries"),
            "CHANGE_AUDIT_READ": ("change_audit", "read", "Change audit"),
            "LEAVE_READ": ("leave", "read", "All users' leave & WFH"),
            "CONTEXT_READ": ("context", "read", "Project context"),
            "PEOPLE_CONTEXT_READ": ("people_context", "read", "People context"),
        }

    def test_scope_enum_has_required_permission(self):
        items = self.query_check("query { enums { ApiTokenScopes { key requiredPermission } } }")["data"]["enums"][
            "ApiTokenScopes"
        ]
        assert {item["key"]: item["requiredPermission"] for item in items if item["requiredPermission"]} == {
            "TASK_WRITE": "Manage tasks",
            "CONTRACT_WRITE": "Manage contracts",
            "PROJECT_WRITE": "Manage projects",
            "DEADLINE_WRITE": "Manage deadlines",
            "EVENT_WRITE": "Manage events",
            "QUOTE_WRITE": "Manage quotes",
            "TIME_ENTRY_READ": "View or manage all time entries",
            "TIME_ENTRY_WRITE": "Manage all time entries",
            "LEAVE_READ": "View or manage all time entries",
            "CHANGE_AUDIT_READ": "Manage time entries, tasks, contracts, projects, deadlines, events or quotes",
        }

    def test_scope_permissions_exist(self):
        for permissions, _label in API_TOKEN_SCOPE_PERMISSIONS.values():
            for permission in permissions:
                app_label, codename = permission.split(".")
                assert Permission.objects.filter(
                    content_type__app_label=app_label,
                    codename=codename,
                ).exists(), permission

    def test_change_audit_permissions_match_its_query(self):
        permissions, _label = API_TOKEN_SCOPE_PERMISSIONS[ApiTokenScope.CHANGE_AUDIT_READ]
        assert set(permissions) == set(CHANGE_BATCH_PERMS)

    def test_read_permissions_match_their_queries(self):
        for scope in (ApiTokenScope.TIME_ENTRY_READ, ApiTokenScope.LEAVE_READ):
            permissions, _label = API_TOKEN_SCOPE_PERMISSIONS[scope]
            assert set(permissions) == set(TIME_ENTRY_READ_PERMS), scope

    def test_usable_scopes(self):
        query = "query { private { myUsableApiTokenScopes } }"
        needs_permission = {scope.name for scope in API_TOKEN_SCOPE_PERMISSIONS}
        all_scopes = {scope.name for scope in ApiTokenScope}

        user = UserFactory.create()
        self.force_login(user)
        assert set(self.query_check(query)["data"]["private"]["myUsableApiTokenScopes"]) == (all_scopes - needs_permission)

        user.user_permissions.add(Permission.objects.get(codename="manage_tasks"))
        user = User.objects.get(pk=user.pk)  # Clears the permission cache
        self.force_login(user)
        assert set(self.query_check(query)["data"]["private"]["myUsableApiTokenScopes"]) == (
            all_scopes - needs_permission | {"TASK_WRITE", "CHANGE_AUDIT_READ"}
        )

        superuser = UserFactory.create(is_superuser=True)
        self.force_login(superuser)
        assert set(self.query_check(query)["data"]["private"]["myUsableApiTokenScopes"]) == all_scopes

    def test_network_enum(self):
        content = self.query_check("query { enums { ApiTokenAllowedNetworks { key label } } }")
        assert content["data"]["enums"]["ApiTokenAllowedNetworks"] == [{"key": "OFFICE", "label": "Office network"}]

    def test_lists_allowed_networks(self):
        user = UserFactory.create()
        office = ApiTokenFactory.create(user=user, allowed_networks=["office"])
        anywhere = ApiTokenFactory.create(user=user, allowed_networks=[])
        self.force_login(user)
        tokens = self.query_check("query { private { myApiTokens { id allowedNetworks } } }")["data"]["private"][
            "myApiTokens"
        ]
        assert {token["id"]: token["allowedNetworks"] for token in tokens} == {
            self.gID(office.pk): ["OFFICE"],
            self.gID(anywhere.pk): [],
        }

    def test_other_enums_have_no_extra_fields(self):
        content = self.query_check(
            "query { enums { TimeEntryStatus { key label description } } }",
            assert_errors=True,
        )
        assert "Cannot query field 'description'" in content["errors"][0]["message"]
