import io
import typing
from unittest import mock

import pytest
from django.apps import apps
from django.contrib.auth.models import Group, Permission
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.user import groups as groups_module
from apps.user.factories import UserFactory
from apps.user.groups import GROUPS, HR, PROJECT_MANAGER, QUOTE_MANAGER, sync_groups, sync_groups_after_migrate
from apps.user.models import User
from main.tests import TestCase


def group_perms(name: str) -> set[str]:
    return {
        f"{perm.content_type.app_label}.{perm.codename}"
        for perm in Group.objects.get(name=name).permissions.select_related("content_type")
    }


def get_perm(name: str) -> Permission:
    app_label, codename = name.split(".")
    return Permission.objects.get(content_type__app_label=app_label, codename=codename)


def run_command(*args) -> str:
    out = io.StringIO()
    call_command("sync_groups", *args, stdout=out)
    return out.getvalue()


class TestSyncGroups(TestCase):
    def test_every_codename_exists(self):
        for name, perms in GROUPS.items():
            assert len(perms) == len(set(perms)), name
            for perm in perms:
                assert get_perm(perm), perm

    def test_post_migrate_created_the_groups(self):
        for name, perms in GROUPS.items():
            assert group_perms(name) == set(perms), name

    def test_hr_reads_leave_and_time_totals_only(self):
        assert group_perms(HR) == {"track.view_all_time_entries"}
        Group.objects.filter(name=HR).delete()
        assert "Create group 'HR'" in run_command()
        assert group_perms(HR) == {"track.view_all_time_entries"}

    def test_rerun_changes_nothing(self):
        assert sync_groups() == []
        assert run_command() == "The groups match the group map.\n"
        assert run_command("--dry-run") == "The groups match the group map.\n"

    def test_restores_drift(self):
        group = Group.objects.get(name=PROJECT_MANAGER)
        group.permissions.remove(get_perm("track.manage_tasks"))
        group.permissions.add(get_perm("user.delete_user"))

        output = run_command("--dry-run")
        assert "Project Manager: add track.manage_tasks" in output
        assert "Project Manager: remove user.delete_user" in output
        assert "Dry run" in output
        assert "track.manage_tasks" not in group_perms(PROJECT_MANAGER)
        assert "user.delete_user" in group_perms(PROJECT_MANAGER)

        output = run_command()
        assert "Project Manager: add track.manage_tasks" in output
        assert group_perms(PROJECT_MANAGER) == set(GROUPS[PROJECT_MANAGER])
        assert sync_groups() == []

    def test_creates_a_missing_group(self):
        Group.objects.filter(name=QUOTE_MANAGER).delete()
        assert "Create group 'Quote Manager'" in run_command("--dry-run")
        assert not Group.objects.filter(name=QUOTE_MANAGER).exists()
        run_command()
        assert group_perms(QUOTE_MANAGER) == set(GROUPS[QUOTE_MANAGER])

    def test_renames_the_old_group(self):
        Group.objects.filter(name=PROJECT_MANAGER).delete()
        old_group = Group.objects.create(name="Project Managers")
        old_group.permissions.add(get_perm("project.view_project"), get_perm("user.add_user"))
        member = UserFactory.create(is_staff=True)
        member.groups.add(old_group)

        assert "Rename group 'Project Managers' to 'Project Manager'" in run_command("--dry-run")
        assert Group.objects.filter(name="Project Managers").exists()

        run_command()
        group = Group.objects.get(name=PROJECT_MANAGER)
        assert group.pk == old_group.pk
        assert not Group.objects.filter(name="Project Managers").exists()
        assert list(User.objects.filter(groups=group)) == [member]
        assert group_perms(PROJECT_MANAGER) == set(GROUPS[PROJECT_MANAGER])

    def test_keeps_the_old_group_when_the_new_one_exists(self):
        old_group = Group.objects.create(name="Project Managers")
        old_group.permissions.add(get_perm("user.add_user"))
        assert sync_groups() == []
        old_group.refresh_from_db()
        assert old_group.name == "Project Managers"
        assert group_perms("Project Managers") == {"user.add_user"}

    def test_leaves_users_and_other_groups_alone(self):
        other_group = Group.objects.create(name="Other")
        other_group.permissions.add(get_perm("user.add_user"))
        member = UserFactory.create(is_staff=False, is_superuser=False)
        member.groups.add(Group.objects.get(name=PROJECT_MANAGER), other_group)
        member.user_permissions.add(get_perm("user.delete_user"))
        superuser = UserFactory.create(is_staff=True, is_superuser=True)
        Group.objects.get(name=PROJECT_MANAGER).permissions.clear()
        Group.objects.filter(name=QUOTE_MANAGER).delete()

        run_command()
        member.refresh_from_db()
        superuser.refresh_from_db()
        assert (member.is_staff, member.is_superuser, member.is_active) == (False, False, True)
        assert (superuser.is_staff, superuser.is_superuser) == (True, True)
        assert set(member.groups.values_list("name", flat=True)) == {PROJECT_MANAGER, "Other"}
        assert list(member.user_permissions.values_list("codename", flat=True)) == ["delete_user"]
        assert not superuser.groups.exists()
        assert not User.objects.filter(groups__name=QUOTE_MANAGER).exists()
        assert group_perms("Other") == {"user.add_user"}

    def test_missing_permission_fails(self):
        groups = {**GROUPS, QUOTE_MANAGER: [*GROUPS[QUOTE_MANAGER], "standup.publish_quote"]}
        with mock.patch.object(groups_module, "GROUPS", groups):
            with pytest.raises(CommandError, match="standup.publish_quote"):
                run_command()
            with pytest.raises(CommandError, match="standup.publish_quote"):
                run_command("--dry-run")
        assert group_perms(QUOTE_MANAGER) == set(GROUPS[QUOTE_MANAGER])


class TestSyncGroupsAfterMigrate(TestCase):
    @staticmethod
    def app_configs() -> list:
        return [app for app in apps.get_app_configs() if app.models_module is not None]

    def drift(self) -> Group:
        group = Group.objects.get(name=QUOTE_MANAGER)
        group.permissions.remove(get_perm("standup.manage_quotes"))
        return group

    def test_runs_on_the_last_app_only(self):
        self.drift()
        for app_config in self.app_configs()[:-1]:
            sync_groups_after_migrate(sender=app_config, using="default")
        assert "standup.manage_quotes" not in group_perms(QUOTE_MANAGER)

        with self.assertLogs("apps.user.groups", "INFO") as logs:
            sync_groups_after_migrate(sender=self.app_configs()[-1], using="default")
        assert group_perms(QUOTE_MANAGER) == set(GROUPS[QUOTE_MANAGER])
        assert logs.output == [
            "INFO:apps.user.groups:Synced admin group 'Quote Manager': 1 permissions added, 0 removed",
        ]

    def test_skips_when_a_permission_is_missing(self):
        self.drift()
        groups: dict[str, typing.Any] = {**GROUPS, QUOTE_MANAGER: [*GROUPS[QUOTE_MANAGER], "standup.publish_quote"]}
        with (
            mock.patch.object(groups_module, "GROUPS", groups),
            self.assertLogs("apps.user.groups", "WARNING") as logs,
        ):
            sync_groups_after_migrate(sender=self.app_configs()[-1], using="default")
        assert "standup.publish_quote" in logs.output[0]
        assert "standup.manage_quotes" not in group_perms(QUOTE_MANAGER)

    def test_skips_until_the_auth_tables_exist(self):
        self.drift()
        auth_tables = {"auth_permission", "auth_group", "auth_group_permissions"}
        tables = [table for table in connection.introspection.table_names() if table not in auth_tables]
        with (
            mock.patch.object(connection.introspection, "table_names", return_value=tables),
            CaptureQueriesContext(connection) as queries,
            self.assertLogs("apps.user.groups", "INFO") as logs,
        ):
            sync_groups_after_migrate(sender=self.app_configs()[-1], using="default")
        assert not [query["sql"] for query in queries.captured_queries if "auth_" in query["sql"]]
        assert logs.output == [
            "INFO:apps.user.groups:Skipped syncing the admin groups: tables don't exist yet: "
            "auth_group, auth_group_permissions, auth_permission",
        ]
        assert "standup.manage_quotes" not in group_perms(QUOTE_MANAGER)
