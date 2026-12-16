import importlib
from unittest import mock

import pytest
from django.apps import apps
from django.db import IntegrityError, transaction

from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.track.factories import ContractFactory, TaskFactory
from apps.track.models import Contract, Task
from apps.user.factories import UserFactory
from main.tests import TestCase
from utils.ulid import validate_ulid

client_id_migration = importlib.import_module("apps.track.migrations.0026_contract_task_client_id")


class TestClientIdMigration(TestCase):
    def test_fill_gives_every_row_a_unique_ulid(self):
        user = UserFactory.create()
        ur_kwargs = dict(created_by=user, modified_by=user)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        contracts = ContractFactory.create_batch(3, project=project, **ur_kwargs)
        TaskFactory.create_batch(5, contract=contracts[0], **ur_kwargs)
        before = set(Contract.objects.values_list("client_id", flat=True)) | set(
            Task.objects.values_list("client_id", flat=True),
        )

        # Chunks smaller than the number of rows
        with mock.patch.object(client_id_migration, "CHUNK_SIZE", 2):
            client_id_migration.fill_client_ids(apps, None)

        for model, count in ((Contract, 3), (Task, 5)):
            client_ids = list(model.objects.values_list("client_id", flat=True))
            assert len(client_ids) == count
            assert len(set(client_ids)) == count
            for client_id in client_ids:
                assert client_id
                assert client_id not in before
                validate_ulid(client_id)


class TestClientIdDefault(TestCase):
    def test_factory_rows_get_unique_ulids(self):
        user = UserFactory.create()
        ur_kwargs = dict(created_by=user, modified_by=user)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        contracts = ContractFactory.create_batch(2, project=project, **ur_kwargs)
        tasks = TaskFactory.create_batch(2, contract=contracts[0], **ur_kwargs)
        client_ids = [row.client_id for row in [*contracts, *tasks]]
        assert len(set(client_ids)) == 4
        for client_id in client_ids:
            validate_ulid(client_id)

    def test_database_rejects_blank_and_duplicate(self):
        user = UserFactory.create()
        ur_kwargs = dict(created_by=user, modified_by=user)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        contract = ContractFactory.create(project=project, **ur_kwargs)
        task = TaskFactory.create(contract=contract, **ur_kwargs)
        for factory, kwargs, existing in (
            (ContractFactory, dict(project=project), contract),
            (TaskFactory, dict(contract=contract), task),
        ):
            for client_id in ("", existing.client_id):
                with pytest.raises(IntegrityError), transaction.atomic():
                    factory.create(client_id=client_id, **kwargs, **ur_kwargs)
