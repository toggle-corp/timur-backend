import typing

from django.contrib.messages import get_messages
from django.urls import reverse

from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import Contract, Task, TimeEntry
from apps.user.factories import UserFactory
from main.tests import TestCase, TransactionTestCase


class AdminChangeFormMixin:
    user: typing.Any
    contract: Contract

    def create_records(self):
        self.superuser = UserFactory.create(is_staff=True, is_superuser=True)
        self.user = UserFactory.create()
        ur_kwargs = dict(created_by=self.user, modified_by=self.user)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        self.contract = ContractFactory.create(project=project, **ur_kwargs)
        self.task = TaskFactory.create(contract=self.contract, name="Old name", **ur_kwargs)
        self.time_entry = TimeEntryFactory.create(user=self.user, task=self.task, date="2024-01-10", duration=30)

    def task_form_data(self, **kwargs) -> dict:
        return {"name": "New name", "contract": self.contract.pk, "estimated_hours": "", **kwargs}

    def time_entry_form_data(self, **kwargs) -> dict:
        return {
            "user": self.user.pk,
            "task": self.task.pk,
            "date": "2024-01-10",
            "status": TimeEntry.Status.DONE,
            "description": "",
            "duration": 45,
            "is_billable": "on",
            **kwargs,
        }


class TestAdminChangeForm(AdminChangeFormMixin, TestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.create_records()
        self.client.force_login(self.superuser)

    def test_change_form_page(self):
        for url in [
            reverse("admin:track_task_change", args=[self.task.pk]),
            reverse("admin:track_timeentry_change", args=[self.time_entry.pk]),
        ]:
            assert self.client.get(url).status_code == 200, url

    def test_change_task(self):
        response = self.client.post(reverse("admin:track_task_change", args=[self.task.pk]), self.task_form_data())
        assert response.status_code == 302, response.content
        self.task.refresh_from_db()
        assert self.task.name == "New name"
        assert self.task.modified_by == self.superuser

    def test_change_time_entry(self):
        response = self.client.post(
            reverse("admin:track_timeentry_change", args=[self.time_entry.pk]),
            self.time_entry_form_data(),
        )
        assert response.status_code == 302, response.content
        self.time_entry.refresh_from_db()
        assert self.time_entry.duration == 45

    def test_delete_task(self):
        self.time_entry.delete()
        response = self.client.post(reverse("admin:track_task_delete", args=[self.task.pk]), {"post": "yes"})
        assert response.status_code == 302, response.content
        assert not Task.objects.filter(pk=self.task.pk).exists()


class TestAdminChangeFormOfLockedRow(AdminChangeFormMixin, TransactionTestCase):
    """
    Another transaction holds the row lock while an editor saves the admin change form of the row
    """

    @typing.override
    def setUp(self):
        super().setUp()
        self.create_records()
        self.client.force_login(self.superuser)

    def assert_does_not_exist_redirect(self, response):
        assert response.status_code == 302, response.content
        assert response.url == reverse("admin:index")
        messages = [str(message) for message in get_messages(response.wsgi_request)]
        assert len(messages) == 1, messages
        assert messages[0].endswith("doesn’t exist. Perhaps it was deleted?"), messages

    def test_task_deleted_meanwhile_is_not_recreated(self):
        self.time_entry.delete()
        self.hold_row_lock(self.task, lambda task: task.delete())
        response = self.client.post(reverse("admin:track_task_change", args=[self.task.pk]), self.task_form_data())
        self.assert_does_not_exist_redirect(response)
        assert not Task.objects.filter(pk=self.task.pk).exists()

    def test_time_entry_deleted_meanwhile_is_not_recreated(self):
        self.hold_row_lock(self.time_entry, lambda entry: entry.delete())
        response = self.client.post(
            reverse("admin:track_timeentry_change", args=[self.time_entry.pk]),
            self.time_entry_form_data(),
        )
        self.assert_does_not_exist_redirect(response)
        assert not TimeEntry.objects.filter(pk=self.time_entry.pk).exists()

    def test_change_waits_for_the_lock(self):
        def rename(task: Task):
            task.name = "Name of the other transaction"
            task.estimated_hours = 5
            task.save(update_fields=("name", "estimated_hours"))

        self.hold_row_lock(self.task, rename)
        response = self.client.post(
            reverse("admin:track_task_change", args=[self.task.pk]),
            self.task_form_data(estimated_hours=8),
        )
        assert response.status_code == 302, response.content
        self.task.refresh_from_db()
        # The editor's posted values are written after the other transaction commits
        assert self.task.name == "New name"
        assert self.task.estimated_hours == 8
