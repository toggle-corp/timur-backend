import datetime
import typing
from unittest import mock

from django.contrib.auth.models import Permission
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from reversion.models import Version
from ulid import ULID

from apps.api_token.tests.test_scopes import ScopeTestCase
from apps.common import admin as common_admin
from apps.common.factories import EventFactory
from apps.common.models import Event
from apps.project import admin as project_admin
from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.project.models import Deadline, ProjectRepository, ProjectSlackChannel
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import ChangeBatch, ChangeBatchItem, Contract, ContractChange, Task, TimeEntry
from apps.user.factories import UserFactory, group_member
from apps.user.groups import PROJECT_MANAGER, QUOTE_MANAGER
from main.tests import TestCase


class TestTimeEntryAdmin(TestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.superuser = UserFactory.create(is_staff=True, is_superuser=True)
        cls.user = UserFactory.create()
        ur_kwargs = dict(created_by=cls.user, modified_by=cls.user)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        cls.task = TaskFactory.create(contract=ContractFactory.create(project=project, **ur_kwargs), **ur_kwargs)

    @typing.override
    def setUp(self):
        super().setUp()
        self.client.force_login(self.superuser)

    def versions(self, time_entry: TimeEntry) -> list[Version]:
        return list(
            Version.objects.filter(content_type__model="timeentry", object_id=str(time_entry.pk))
            .select_related("revision")
            .order_by("id"),
        )

    def test_change_creates_version(self):
        time_entry = TimeEntryFactory.create(user=self.user, task=self.task, date="2024-01-10", duration=30)
        response = self.client.post(
            reverse("admin:track_timeentry_change", args=[time_entry.pk]),
            {
                "user": self.user.pk,
                "task": self.task.pk,
                "date": "2024-01-10",
                "status": TimeEntry.Status.DONE,
                "client_id": time_entry.client_id,
                "description": "",
                "duration": 45,
                "is_billable": "on",
            },
        )
        assert response.status_code == 302, response.content
        time_entry.refresh_from_db()
        assert time_entry.duration == 45
        versions = self.versions(time_entry)
        assert len(versions) == 1
        assert versions[0].field_dict["duration"] == 45
        assert versions[0].revision.user == self.superuser

    def entry_form_data(self, **kwargs) -> dict:
        return {
            "user": self.user.pk,
            "task": self.task.pk,
            "date": "2024-01-10",
            "status": TimeEntry.Status.DONE,
            "description": "",
            "is_billable": "on",
            **kwargs,
        }

    def test_add_client_id(self):
        add_url = reverse("admin:track_timeentry_add")
        response = self.client.get(add_url)
        assert response.status_code == 200
        assert b'data-generate-ulid-for="id_client_id"' in response.content

        response = self.client.post(add_url, self.entry_form_data(client_id="not-a-ulid"))
        assert response.status_code == 200
        assert "client_id" in response.context["adminform"].form.errors

        client_id = str(ULID())
        response = self.client.post(add_url, self.entry_form_data(client_id=client_id))
        assert response.status_code == 302, response.content
        assert TimeEntry.objects.filter(user=self.user, client_id=client_id).exists()

    def test_client_id_read_only_on_change(self):
        time_entry = TimeEntryFactory.create(user=self.user, task=self.task, date="2024-01-10")
        change_url = reverse("admin:track_timeentry_change", args=[time_entry.pk])
        response = self.client.get(change_url)
        assert response.status_code == 200
        assert b"data-generate-ulid-for" not in response.content

        response = self.client.post(change_url, self.entry_form_data(client_id=str(ULID())))
        assert response.status_code == 302, response.content
        old_client_id = time_entry.client_id
        time_entry.refresh_from_db()
        assert time_entry.client_id == old_client_id

    def test_history_page(self):
        time_entry = TimeEntryFactory.create(user=self.user, task=self.task, date="2024-01-10")
        response = self.client.get(reverse("admin:track_timeentry_history", args=[time_entry.pk]))
        assert response.status_code == 200

    def test_billable_actions_create_versions(self):
        billable, already_non_billable = [
            TimeEntryFactory.create(user=self.user, task=self.task, date="2024-01-10", is_billable=is_billable)
            for is_billable in (True, False)
        ]
        changelist_url = reverse("admin:track_timeentry_changelist")

        response = self.client.post(
            changelist_url,
            {"action": "flag_as_non_billable", "_selected_action": [billable.pk, already_non_billable.pk]},
        )
        assert response.status_code == 302
        billable.refresh_from_db()
        assert billable.is_billable is False
        versions = self.versions(billable)
        assert [version.field_dict["is_billable"] for version in versions] == [False]
        assert versions[0].revision.user == self.superuser
        assert versions[0].revision.comment == "Marked as non-billable"
        # Entries that already have the value are not saved again
        assert self.versions(already_non_billable) == []

        response = self.client.post(changelist_url, {"action": "flag_as_billable", "_selected_action": [billable.pk]})
        assert response.status_code == 302
        billable.refresh_from_db()
        assert billable.is_billable is True
        assert [version.field_dict["is_billable"] for version in self.versions(billable)] == [False, True]


class TestAdminActionPermissions(TestCase):
    """
    Bulk actions need the change permission of the model
    """

    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.user = UserFactory.create()
        ur_kwargs = dict(created_by=cls.user, modified_by=cls.user)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        task = TaskFactory.create(contract=ContractFactory.create(project=project, **ur_kwargs), **ur_kwargs)
        cls.time_entry = TimeEntryFactory.create(user=cls.user, task=task, date="2024-01-10", is_billable=True)
        cls.event = EventFactory.create(
            start_date=datetime.date(2026, 12, 24),
            end_date=datetime.date(2026, 12, 25),
            google_calendar_sync_status=Event.GoogleCalendarSyncStatus.PENDING,
            **ur_kwargs,
        )
        cls.deadline = Deadline.objects.create(
            project=project,
            name="Release",
            start_date=datetime.date(2026, 12, 1),
            end_date=datetime.date(2026, 12, 31),
            google_calendar_sync_status=Deadline.GoogleCalendarSyncStatus.PENDING,
            **ur_kwargs,
        )

    @staticmethod
    def staff_with(*codenames: str):
        staff = UserFactory.create(is_staff=True)
        staff.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
        return staff

    def action_names(self, changelist: str) -> list[str]:
        response = self.client.get(reverse(changelist))
        assert response.status_code == 200
        action_form = response.context["action_form"]
        return [name for name, _ in action_form.fields["action"].choices if name] if action_form else []

    def run_actions(self):
        self.client.post(
            reverse("admin:track_timeentry_changelist"),
            {"action": "flag_as_non_billable", "_selected_action": [self.time_entry.pk]},
        )
        for changelist, pk in (
            ("admin:common_event_changelist", self.event.pk),
            ("admin:project_deadline_changelist", self.deadline.pk),
        ):
            self.client.post(reverse(changelist), {"action": "sync_with_google_calendar", "_selected_action": [pk]})

    def test_view_permission_is_not_enough(self):
        self.client.force_login(self.staff_with("view_timeentry", "view_event", "view_deadline"))
        assert self.action_names("admin:track_timeentry_changelist") == []
        assert self.action_names("admin:common_event_changelist") == []
        assert self.action_names("admin:project_deadline_changelist") == []
        with (
            mock.patch.object(common_admin, "sync_rows_with_google_calendar") as sync_event,
            mock.patch.object(project_admin, "sync_rows_with_google_calendar") as sync_deadline,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.run_actions()
        assert sync_event.call_count == 0
        assert sync_deadline.call_count == 0
        self.time_entry.refresh_from_db()
        assert self.time_entry.is_billable is True

    def test_change_permission_runs_the_actions(self):
        self.client.force_login(group_member(PROJECT_MANAGER))
        assert self.action_names("admin:track_timeentry_changelist") == ["flag_as_non_billable", "flag_as_billable"]
        assert self.action_names("admin:common_event_changelist") == ["delete_selected", "sync_with_google_calendar"]
        assert self.action_names("admin:project_deadline_changelist") == [
            "delete_selected",
            "sync_with_google_calendar",
        ]
        with (
            mock.patch.object(common_admin, "sync_rows_with_google_calendar") as sync_event,
            mock.patch.object(project_admin, "sync_rows_with_google_calendar") as sync_deadline,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.run_actions()
        sync_event.assert_called_once_with(Event, [self.event.pk])
        sync_deadline.assert_called_once_with(Deadline, [self.deadline.pk])
        self.time_entry.refresh_from_db()
        assert self.time_entry.is_billable is False


class TestTaskAndContractAdminClientId(TestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.superuser = UserFactory.create(is_staff=True, is_superuser=True)
        ur_kwargs = dict(created_by=cls.superuser, modified_by=cls.superuser)
        cls.project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        cls.contract = ContractFactory.create(project=cls.project, **ur_kwargs)

    @typing.override
    def setUp(self):
        super().setUp()
        self.client.force_login(self.superuser)

    def form_data(self, model: str, **kwargs) -> dict:
        if model == "contract":
            data = {
                "name": "Support",
                "description": "",
                "project": self.project.pk,
                "tasks-TOTAL_FORMS": 0,
                "tasks-INITIAL_FORMS": 0,
                "hours_moved_in-TOTAL_FORMS": 0,
                "hours_moved_in-INITIAL_FORMS": 0,
                "hours_moved_out-TOTAL_FORMS": 0,
                "hours_moved_out-INITIAL_FORMS": 0,
            }
        else:
            data = {"name": "Review", "contract": self.contract.pk}
        return {**data, **kwargs}

    def test_add_form_has_generated_ulid(self):
        for model in ("contract", "task"):
            response = self.client.get(reverse(f"admin:track_{model}_add"))
            assert response.status_code == 200
            assert b'data-generate-ulid-for="id_client_id"' in response.content
            client_id = response.context["adminform"].form["client_id"].value()
            ULID.from_str(client_id)

    def test_add_validates_client_id(self):
        task = TaskFactory.create(contract=self.contract, created_by=self.superuser, modified_by=self.superuser)
        for model, model_class, existing in (("contract", Contract, self.contract), ("task", Task, task)):
            add_url = reverse(f"admin:track_{model}_add")
            for invalid in ("not-a-ulid", str(ULID()).lower(), existing.client_id):
                response = self.client.post(add_url, self.form_data(model, client_id=invalid))
                assert response.status_code == 200, (model, invalid)
                assert "client_id" in response.context["adminform"].form.errors, (model, invalid)
            client_id = str(ULID())
            response = self.client.post(add_url, self.form_data(model, client_id=client_id))
            assert response.status_code == 302, response.content
            created = model_class.objects.get(client_id=client_id)
            assert (created.created_by, created.modified_by) == (self.superuser, self.superuser)

    def test_hours_move_between_contracts(self):
        url = reverse("admin:track_contract_change", args=[self.contract.pk])
        other = ContractFactory.create(
            project=self.project,
            actual_hours=50,
            created_by=self.superuser,
            modified_by=self.superuser,
        )
        move = {
            "hours_moved_out-TOTAL_FORMS": 1,
            "hours_moved_out-0-from_contract": self.contract.pk,
            "hours_moved_out-0-to_contract": other.pk,
            "hours_moved_out-0-date": "2026-08-15",
            "hours_moved_out-0-hours": 20,
            "hours_moved_out-0-description": "Testing moved to the next phase",
        }
        for invalid in ({"hours_moved_out-0-to_contract": self.contract.pk}, {"hours_moved_out-0-hours": -20}):
            response = self.client.post(url, self.form_data("contract", actual_hours=100, **{**move, **invalid}))
            assert response.status_code == 200, invalid
            assert not ContractChange.objects.exists()

        response = self.client.post(url, self.form_data("contract", actual_hours=100, **move))
        assert response.status_code == 302, response.content
        change = ContractChange.objects.get()
        assert (change.from_contract, change.to_contract, change.hours) == (self.contract, other, 20)
        assert change.created_by == self.superuser
        for contract, adjusted in ((self.contract, "80.0"), (other, "70.0")):
            response = self.client.get(reverse("admin:track_contract_change", args=[contract.pk]))
            self.assertContains(response, f'<div class="readonly">{adjusted}</div>')

    def test_a_new_contract_with_hours_moved_in(self):
        response = self.client.post(
            reverse("admin:track_contract_add"),
            self.form_data(
                "contract",
                client_id=str(ULID()),
                **{
                    "hours_moved_in-TOTAL_FORMS": 1,
                    "hours_moved_in-0-from_contract": self.contract.pk,
                    "hours_moved_in-0-date": "2026-08-15",
                    "hours_moved_in-0-hours": 20,
                    "hours_moved_in-0-description": "Testing moved to the next phase",
                },
            ),
        )
        assert response.status_code == 302, response.content
        assert ContractChange.objects.get().from_contract == self.contract

    def test_client_id_read_only_on_change(self):
        task = TaskFactory.create(contract=self.contract, created_by=self.superuser, modified_by=self.superuser)
        for model, instance in (("contract", self.contract), ("task", task)):
            change_url = reverse(f"admin:track_{model}_change", args=[instance.pk])
            response = self.client.get(change_url)
            assert response.status_code == 200
            assert b"data-generate-ulid-for" not in response.content
            old_client_id = instance.client_id
            response = self.client.post(change_url, self.form_data(model, client_id=str(ULID())))
            assert response.status_code == 302, response.content
            instance.refresh_from_db()
            assert instance.client_id == old_client_id


class TestChangeBatchAdmin(TestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.superuser = UserFactory.create(is_staff=True, is_superuser=True)
        user = UserFactory.create()
        ur_kwargs = dict(created_by=user, modified_by=user)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        task = TaskFactory.create(contract=ContractFactory.create(project=project, **ur_kwargs), **ur_kwargs)
        self.batch = ChangeBatch.objects.create(
            kind=ChangeBatch.Kind.TIME_ENTRY,
            actor=self.superuser,
            auth_method=ChangeBatch.AuthMethod.SESSION,
            reason="Reallocation",
        )
        ChangeBatchItem.objects.create(
            batch=self.batch,
            index=0,
            kind=ChangeBatch.Kind.TIME_ENTRY,
            action=ChangeBatchItem.Action.CREATE,
            user=user,
            after={"task": str(task.pk)},
        )

    def test_superuser_can_view_read_only(self):
        self.client.force_login(self.superuser)
        changelist_url = reverse("admin:track_changebatch_changelist")
        assert self.client.get(changelist_url).status_code == 200
        user_id = self.batch.items.get().user_id
        for params in [
            {"actor": self.superuser.pk},
            {"items__user": user_id},
            {"state": ChangeBatch.State.PLANNED},
            {"kind": ChangeBatch.Kind.TIME_ENTRY},
        ]:
            response = self.client.get(changelist_url, params)
            assert response.status_code == 200
            assert response.context["cl"].result_count == 1
        assert self.client.get(reverse("admin:track_changebatch_change", args=[self.batch.pk])).status_code == 200
        assert self.client.get(reverse("admin:track_changebatch_add")).status_code == 403

    def test_item_count_with_affected_user_filter(self):
        user = self.batch.items.get().user
        other_user = UserFactory.create()
        for index, item_user in [(1, user), (2, other_user)]:
            ChangeBatchItem.objects.create(
                batch=self.batch,
                index=index,
                kind=ChangeBatch.Kind.TIME_ENTRY,
                action=ChangeBatchItem.Action.DELETE,
                target_id=index,
                user=item_user,
            )
        self.client.force_login(self.superuser)
        changelist_url = reverse("admin:track_changebatch_changelist")
        for params in [{}, {"items__user": user.pk}, {"items__user": other_user.pk}]:
            response = self.client.get(changelist_url, params)
            assert response.status_code == 200
            assert [batch.item_count for batch in response.context["cl"].result_list] == [3], params

    def test_staff_needs_view_permission(self):
        staff = UserFactory.create(is_staff=True)
        # Every track permission, the manage ones included, but none on batches
        staff.user_permissions.add(
            *Permission.objects.filter(content_type__app_label="track").exclude(
                content_type__model__in=["changebatch", "changebatchitem"],
            ),
        )
        self.client.force_login(staff)
        assert self.client.get(reverse("admin:track_changebatch_changelist")).status_code == 403
        assert self.client.get(reverse("admin:track_changebatch_change", args=[self.batch.pk])).status_code == 403

    def test_group_members_view_read_only(self):
        self.client.force_login(group_member(PROJECT_MANAGER))
        change_url = reverse("admin:track_changebatch_change", args=[self.batch.pk])
        response = self.client.get(reverse("admin:track_changebatch_changelist"))
        assert response.status_code == 200
        assert response.context["cl"].result_count == 1
        response = self.client.get(change_url)
        assert response.status_code == 200
        assert [item.kind for item in response.context["inline_admin_formsets"][0].formset.queryset] == [
            ChangeBatch.Kind.TIME_ENTRY,
        ]
        assert self.client.post(change_url, {"reason": "Changed"}).status_code == 403
        assert self.client.get(reverse("admin:track_changebatch_add")).status_code == 403
        assert self.client.get(reverse("admin:track_changebatch_delete", args=[self.batch.pk])).status_code == 403
        self.batch.refresh_from_db()
        assert self.batch.reason == "Reallocation"


class TestChangeBatchAdminKinds(TestCase):
    """
    Non-superusers see the batches, and items, of the kinds they can manage
    """

    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.actor = UserFactory.create()
        cls.batches = {}
        for kind in ChangeBatch.Kind:
            batch = ChangeBatch.objects.create(
                kind=kind,
                actor=cls.actor,
                auth_method=ChangeBatch.AuthMethod.SESSION,
                reason="Test",
            )
            ChangeBatchItem.objects.create(
                batch=batch,
                index=0,
                kind=kind,
                action=ChangeBatchItem.Action.UPDATE,
                target_id=1,
            )
            cls.batches[kind] = batch
        # A contract move with a follow-on deadline item
        contract_batch = cls.batches[ChangeBatch.Kind.CONTRACT]
        ChangeBatchItem.objects.create(
            batch=contract_batch,
            index=1,
            kind=ChangeBatch.Kind.DEADLINE,
            action=ChangeBatchItem.Action.UPDATE,
            target_id=2,
            caused_by_item=contract_batch.items.get(index=0),
        )

    def viewer(self, *codenames: str):
        user = UserFactory.create(is_staff=True)
        user.user_permissions.add(
            *Permission.objects.filter(codename__in=["view_changebatch", "view_changebatchitem", *codenames]),
        )
        return user

    def visible_kinds(self, user) -> list[int]:
        self.client.force_login(user)
        response = self.client.get(reverse("admin:track_changebatch_changelist"))
        assert response.status_code == 200
        return sorted(batch.kind for batch in response.context["cl"].queryset)

    def inline_kinds(self, user, batch: ChangeBatch) -> list[int]:
        self.client.force_login(user)
        response = self.client.get(reverse("admin:track_changebatch_change", args=[batch.pk]))
        assert response.status_code == 200
        return [item.kind for item in response.context["inline_admin_formsets"][0].formset.queryset]

    def test_project_manager_sees_every_kind(self):
        project_manager = group_member(PROJECT_MANAGER)
        assert self.visible_kinds(project_manager) == sorted(ChangeBatch.Kind.values)
        contract_batch = self.batches[ChangeBatch.Kind.CONTRACT]
        assert self.inline_kinds(project_manager, contract_batch) == [ChangeBatch.Kind.CONTRACT, ChangeBatch.Kind.DEADLINE]

    def test_quote_manager_sees_quote_batches(self):
        quote_manager = group_member(QUOTE_MANAGER)
        assert self.visible_kinds(quote_manager) == [ChangeBatch.Kind.QUOTE]
        response = self.client.get(reverse("admin:track_changebatch_change", args=[self.batches[ChangeBatch.Kind.TASK].pk]))
        assert response.status_code == 302

    def test_items_of_other_kinds_are_hidden(self):
        contract_manager = self.viewer("manage_contracts")
        assert self.visible_kinds(contract_manager) == [ChangeBatch.Kind.CONTRACT]
        assert self.inline_kinds(contract_manager, self.batches[ChangeBatch.Kind.CONTRACT]) == [ChangeBatch.Kind.CONTRACT]

    def test_viewer_who_manages_nothing_sees_nothing(self):
        assert self.visible_kinds(self.viewer()) == []

    def test_superuser_sees_every_kind(self):
        superuser = UserFactory.create(is_staff=True, is_superuser=True)
        assert self.visible_kinds(superuser) == sorted(ChangeBatch.Kind.values)
        contract_batch = self.batches[ChangeBatch.Kind.CONTRACT]
        assert self.inline_kinds(superuser, contract_batch) == [ChangeBatch.Kind.CONTRACT, ChangeBatch.Kind.DEADLINE]


def form_data(response) -> dict:
    """
    POST data of an admin change form and its inlines with the shown values
    """
    forms = [response.context["adminform"].form]
    for inline in response.context["inline_admin_formsets"]:
        forms.extend([inline.formset.management_form, *inline.formset.forms])
    values = {field.html_name: field.value() for form in forms for field in form}
    return {name: value for name, value in values.items() if value is not None and value is not False}


class TestTaskRepositoryAdmin(TestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        user = UserFactory.create(is_staff=True, is_superuser=True)
        self.client.force_login(user)
        self.ur = dict(created_by=user, modified_by=user)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**self.ur),
            contractor=ContractorFactory.create(**self.ur),
            **self.ur,
        )
        self.contract = ContractFactory.create(project=project, **self.ur)
        self.repository = ProjectRepository.objects.create(project=project, url="https://github.com/org/api", **self.ur)

    def test_task_with_a_repository_needs_a_contract(self):
        response = self.client.post(
            reverse("admin:track_task_add"),
            {"name": "Booking page", "contract": "", "repository": self.repository.pk},
        )
        assert response.status_code == 200
        assert "contract" in response.context["adminform"].form.errors
        assert not Task.objects.exists()

    def _repository_queries(self) -> int:
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("admin:track_contract_change", args=[self.contract.pk]))
        assert response.status_code == 200
        return sum("project_projectrepository" in query["sql"] for query in queries.captured_queries)

    def test_slack_channels_of_a_project_swap_their_purposes(self):
        project, purpose = self.contract.project, ProjectSlackChannel.Purpose
        for value, channel_id in ((purpose.DISCUSSION, "C0123456789"), (purpose.DEPLOYMENT, "C1123456789")):
            ProjectSlackChannel.objects.create(project=project, purpose=value, channel_id=channel_id, **self.ur)
        url = reverse("admin:project_project_change", args=[project.pk])
        data = {name: value for name, value in form_data(self.client.get(url)).items() if not name.startswith("logo")}
        data["slack_channels-0-purpose"], data["slack_channels-1-purpose"] = purpose.DEPLOYMENT, purpose.DISCUSSION
        assert self.client.post(url, data).status_code == 302
        assert project.slack_channels.get(purpose=purpose.DEPLOYMENT).channel_id == "C0123456789"

    def test_contract_with_many_tasks_is_saved(self):
        TaskFactory.create_batch(200, contract=self.contract, **self.ur)
        url = reverse("admin:track_contract_change", args=[self.contract.pk])
        data = form_data(self.client.get(url))
        assert self.client.post(url, {**data, "name": "Renamed"}).status_code == 302
        self.contract.refresh_from_db()
        assert self.contract.name == "Renamed"

    def test_contract_page_reads_repositories_independent_of_the_number_of_tasks(self):
        TaskFactory.create(contract=self.contract, **self.ur)
        before = self._repository_queries()
        TaskFactory.create_batch(5, contract=self.contract, **self.ur)
        assert self._repository_queries() == before


class TestScopingFolder(ScopeTestCase):
    def test_contract_page_shows_the_folder_or_what_is_missing(self):
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        self.client.force_login(self.user)
        contract = self.task.contract
        url = f"/admin/track/contract/{contract.pk}/change/"
        for page in (url, "/admin/track/contract/add/"):
            assert b"Needs a slug" in self.client.get(page).content
        project = contract.project
        for record, slug in ((project.project_client, "acme"), (project, "booking"), (contract, "app2026")):
            record.slug = slug
            record.save()
        assert b"acme/booking/app2026" in self.client.get(url).content
