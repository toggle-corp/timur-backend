import importlib

from django.apps import apps

from apps.api_token.factories import ApiTokenFactory
from main.tests import TestCase

rename_migration = importlib.import_module("apps.api_token.migrations.0004_rename_time_entry_scopes")


class TestRenameTimeEntryScopesMigration(TestCase):
    def test_forward_and_reverse(self):
        own = ApiTokenFactory.create(scopes=["time_entry:read", "time_entry:write", "journal:read"])
        manager = ApiTokenFactory.create(scopes=["all_time_entry:read", "time_entry:read"])
        manager_write = ApiTokenFactory.create(
            scopes=["all_time_entry:write", "all_time_entry:read", "time_entry:read", "time_entry_audit:read"],
        )
        other = ApiTokenFactory.create(scopes=["project:read"])
        before = {token.pk: list(token.scopes) for token in (own, manager, manager_write, other)}

        rename_migration.forward(apps, None)
        for token in (own, manager, manager_write, other):
            token.refresh_from_db()
        assert own.scopes == ["my_time_entry:read", "my_time_entry:write", "journal:read"]
        assert manager.scopes == ["time_entry:read", "my_time_entry:read"]
        assert manager_write.scopes == [
            "time_entry:write",
            "time_entry:read",
            "my_time_entry:read",
            "time_entry_audit:read",
        ]
        assert other.scopes == ["project:read"]

        rename_migration.reverse(apps, None)
        for token in (own, manager, manager_write, other):
            token.refresh_from_db()
            assert token.scopes == before[token.pk]
