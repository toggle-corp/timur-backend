import datetime
import importlib
import typing
from unittest import mock

import pytest
from django.apps import apps
from django.db import IntegrityError, transaction
from django.urls import reverse
from ulid import ULID

from apps.common.factories import EventFactory
from apps.common.models import Event
from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.project.models import Deadline
from apps.standup.factories import QuoteFactory
from apps.standup.models import Quote
from apps.user.factories import UserFactory
from main.tests import TestCase
from utils.ulid import validate_ulid

MIGRATIONS = {
    Event: importlib.import_module("apps.common.migrations.0004_event_client_id"),
    Deadline: importlib.import_module("apps.project.migrations.0015_deadline_client_id"),
    Quote: importlib.import_module("apps.standup.migrations.0006_quote_client_id"),
}


class ClientIdTestCase(TestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.user = UserFactory.create(is_staff=True, is_superuser=True)
        cls.ur_kwargs = dict(created_by=cls.user, modified_by=cls.user)
        cls.project = ProjectFactory.create(
            project_client=ClientFactory.create(**cls.ur_kwargs),
            contractor=ContractorFactory.create(**cls.ur_kwargs),
            **cls.ur_kwargs,
        )

    def create(self, model: type, **kwargs):
        dates = dict(start_date=datetime.date(2026, 12, 1), end_date=datetime.date(2026, 12, 2))
        if model is Event:
            return EventFactory.create(**dates, **self.ur_kwargs, **kwargs)
        if model is Deadline:
            return Deadline.objects.create(name="Release", project=self.project, **dates, **self.ur_kwargs, **kwargs)
        return QuoteFactory.create(**self.ur_kwargs, **kwargs)


class TestClientIdMigrations(ClientIdTestCase):
    def test_fill_gives_every_row_a_unique_ulid(self):
        for model, migration in MIGRATIONS.items():
            # Rows with ids that aren't positive get a client id too
            rows = [self.create(model, pk=-1), self.create(model, pk=0)]
            rows += [self.create(model) for _ in range(5)]
            before = {row.client_id for row in rows}
            # Chunks smaller than the number of rows
            with mock.patch.object(migration, "CHUNK_SIZE", 2):
                migration.fill_client_ids(apps, None)
            client_ids = list(model.objects.values_list("client_id", flat=True))
            assert len(client_ids) == len(set(client_ids)) == 7, model
            for client_id in client_ids:
                assert client_id not in before
                validate_ulid(client_id)


class TestClientIdDefault(ClientIdTestCase):
    def test_other_create_paths_get_unique_ulids(self):
        for model in MIGRATIONS:
            rows = [self.create(model) for _ in range(2)]
            assert len({row.client_id for row in rows}) == 2
            for row in rows:
                validate_ulid(row.client_id)

    def test_database_rejects_blank_and_duplicate(self):
        for model in MIGRATIONS:
            existing = self.create(model)
            for client_id in ("", existing.client_id):
                with pytest.raises(IntegrityError), transaction.atomic():
                    self.create(model, client_id=client_id)


class TestClientIdAdmin(ClientIdTestCase):
    def test_add_form_generates_and_change_form_locks(self):
        self.client.force_login(self.user)
        for model in MIGRATIONS:
            meta = model._meta
            response = self.client.get(reverse(f"admin:{meta.app_label}_{meta.model_name}_add"))
            assert response.status_code == 200
            assert b'data-generate-ulid-for="id_client_id"' in response.content
            ULID.from_str(response.context["adminform"].form["client_id"].value())

            row = self.create(model)
            response = self.client.get(reverse(f"admin:{meta.app_label}_{meta.model_name}_change", args=[row.pk]))
            assert response.status_code == 200
            assert b"data-generate-ulid-for" not in response.content
            assert row.client_id.encode() in response.content


class TestClientIdField(ClientIdTestCase):
    def test_types_expose_client_id(self):
        self.client.force_login(self.user)
        event = self.create(Event)
        deadline = self.create(Deadline)
        content = self.query_check(
            """
            query ($project: ID!) {
              private {
                events { items { id clientId } }
                project(pk: $project) { deadlines { id clientId } }
              }
            }
            """,
            variables={"project": str(self.project.pk)},
        )
        private = content["data"]["private"]
        assert private["events"]["items"] == [{"id": str(event.pk), "clientId": event.client_id}]
        assert private["project"]["deadlines"] == [{"id": str(deadline.pk), "clientId": deadline.client_id}]
