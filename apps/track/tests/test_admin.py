import typing

from django.urls import reverse
from reversion.models import Version

from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import TimeEntry
from apps.user.factories import UserFactory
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
