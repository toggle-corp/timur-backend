import datetime
import typing

import reversion
from django.contrib import admin
from django.urls import reverse
from reversion.admin import VersionAdmin as ReversionVersionAdmin
from reversion.models import Version, VersionQuerySet

from apps.common.admin import VersionAdmin
from apps.journal.models import Journal
from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.standup.factories import QuoteFactory
from apps.standup.models import Quote
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import TimeEntry
from apps.user.factories import UserFactory, group_member
from apps.user.groups import PROJECT_MANAGER, QUOTE_MANAGER
from main.tests import TestCase


def version_of(obj) -> Version:
    """
    The only version of the object
    """
    return typing.cast("VersionQuerySet", Version.objects.all()).get_for_object(obj).get()


class TestAdminHistory(TestCase):
    """
    Revert (revision) and recover views of the admins that keep a version history
    """

    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.user = UserFactory.create()
        ur = dict(created_by=cls.user, modified_by=cls.user)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur),
            contractor=ContractorFactory.create(**ur),
            **ur,
        )
        cls.task = TaskFactory.create(contract=ContractFactory.create(project=project, **ur), **ur)
        cls.quote_manager = group_member(QUOTE_MANAGER)
        cls.project_manager = group_member(PROJECT_MANAGER)
        cls.superuser = UserFactory.create(is_staff=True, is_superuser=True)

    def create_time_entry(self, description: str) -> TimeEntry:
        return TimeEntryFactory.create(
            user=self.user,
            task=self.task,
            date=datetime.date(2024, 1, 10),
            description=description,
        )

    def create_quote(self, text: str) -> Quote:
        return QuoteFactory.create(text=text, author="Author", created_by=self.user, modified_by=self.user)

    @staticmethod
    def quote_change_data(quote: Quote) -> dict:
        return {"text": quote.text, "author": quote.author, "auto_select": "on" if quote.auto_select else ""}

    # Versions of another model
    def test_recover_of_another_models_version_is_not_found(self):
        with reversion.create_revision():
            entry = self.create_time_entry("original")
        entry_pk = entry.pk
        version = version_of(entry)
        entry.delete()

        self.client.force_login(self.quote_manager)
        response = self.client.post(reverse("admin:standup_quote_recover", args=(version.pk,)), {})

        assert response.status_code == 404
        assert not TimeEntry.objects.filter(pk=entry_pk).exists()

    def test_revert_of_another_models_version_is_not_found(self):
        with reversion.create_revision():
            entry = self.create_time_entry("v1")
        version = version_of(entry)
        entry.description = "v2"
        entry.save()

        self.client.force_login(self.quote_manager)
        response = self.client.post(reverse("admin:standup_quote_revision", args=(entry.pk, version.pk)), {})

        assert response.status_code == 404
        entry.refresh_from_db()
        assert entry.description == "v2"

    def test_revert_through_another_models_admin_is_not_found(self):
        with reversion.create_revision():
            journal = Journal.objects.create(user=self.user, date=datetime.date(2024, 1, 10), journal_text="old")
        version = version_of(journal)
        journal.journal_text = "new"
        journal.save()

        self.client.force_login(self.project_manager)
        response = self.client.post(reverse("admin:journal_journal_revision", args=(journal.pk, version.pk)), {})
        assert response.status_code == 403
        response = self.client.post(reverse("admin:common_event_revision", args=(journal.pk, version.pk)), {})
        assert response.status_code == 404

        journal.refresh_from_db()
        assert journal.journal_text == "new"

    def test_revert_with_a_version_of_another_object_is_not_found(self):
        with reversion.create_revision():
            quote = self.create_quote("v1")
        other = self.create_quote("other")
        version = version_of(quote)

        self.client.force_login(self.quote_manager)
        response = self.client.post(
            reverse("admin:standup_quote_revision", args=(other.pk, version.pk)),
            self.quote_change_data(other),
        )

        assert response.status_code == 404

    # Revisions that span models
    def test_revert_needs_change_permission_on_every_model_in_the_revision(self):
        with reversion.create_revision():
            quote = self.create_quote("v1")
            entry = self.create_time_entry("v1")
        version = version_of(quote)
        Quote.objects.filter(pk=quote.pk).update(text="v2")
        TimeEntry.objects.filter(pk=entry.pk).update(description="v2")

        self.client.force_login(self.quote_manager)
        response = self.client.post(
            reverse("admin:standup_quote_revision", args=(quote.pk, version.pk)),
            {**self.quote_change_data(quote), "text": "v1"},
        )

        assert response.status_code == 403
        quote.refresh_from_db()
        entry.refresh_from_db()
        assert (quote.text, entry.description) == ("v2", "v2")

    def test_recover_needs_add_permission_on_every_model_in_the_revision(self):
        with reversion.create_revision():
            quote = self.create_quote("original")
            entry = self.create_time_entry("original")
        quote_pk, entry_pk = quote.pk, entry.pk
        version = version_of(quote)
        quote.delete()
        entry.delete()

        self.client.force_login(self.quote_manager)
        response = self.client.post(reverse("admin:standup_quote_recover", args=(version.pk,)), {})

        assert response.status_code == 403
        assert not Quote.objects.filter(pk=quote_pk).exists()
        assert not TimeEntry.objects.filter(pk=entry_pk).exists()

    def test_superuser_reverts_a_revision_that_spans_models(self):
        with reversion.create_revision():
            quote = self.create_quote("v1")
            entry = self.create_time_entry("v1")
        version = version_of(quote)
        Quote.objects.filter(pk=quote.pk).update(text="v2")
        TimeEntry.objects.filter(pk=entry.pk).update(description="v2")

        self.client.force_login(self.superuser)
        response = self.client.post(
            reverse("admin:standup_quote_revision", args=(quote.pk, version.pk)),
            {**self.quote_change_data(quote), "text": "v1"},
        )

        assert response.status_code == 302
        quote.refresh_from_db()
        entry.refresh_from_db()
        assert (quote.text, entry.description) == ("v1", "v1")

    # Own model
    def test_revert_own_model(self):
        with reversion.create_revision():
            quote = self.create_quote("v1")
        version = version_of(quote)
        Quote.objects.filter(pk=quote.pk).update(text="v2")

        self.client.force_login(self.quote_manager)
        response = self.client.post(
            reverse("admin:standup_quote_revision", args=(quote.pk, version.pk)),
            {**self.quote_change_data(quote), "text": "v1"},
        )

        assert response.status_code == 302
        quote.refresh_from_db()
        assert quote.text == "v1"

    def test_recover_own_model(self):
        with reversion.create_revision():
            quote = self.create_quote("original")
        quote_pk = quote.pk
        version = version_of(quote)
        quote.delete()

        self.client.force_login(self.quote_manager)
        response = self.client.post(
            reverse("admin:standup_quote_recover", args=(version.pk,)),
            self.quote_change_data(quote),
        )

        assert response.status_code == 302
        assert Quote.objects.filter(pk=quote_pk, text="original").exists()


def test_every_version_admin_extends_the_shared_version_admin():
    loose = [
        type(model_admin).__name__
        for model_admin in admin.site._registry.values()
        if isinstance(model_admin, ReversionVersionAdmin) and not isinstance(model_admin, VersionAdmin)
    ]
    assert loose == []
