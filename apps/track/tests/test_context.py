import datetime
import typing

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.api_token.scopes import ApiTokenScope
from apps.api_token.tests.test_scopes import ScopeTestCase
from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.project.models import Client, Project, ProjectRepository, ProjectSlackChannel
from apps.track.dataloaders import load_project_hours
from apps.track.factories import ContractFactory, TaskFactory
from apps.track.models import Contract, ContractChange

if typing.TYPE_CHECKING:
    from django.db import models

S = ApiTokenScope

PROJECT = """
    query ($pk: ID!) {
      private {
        project(pk: $pk) {
          techLeadId
          projectManagerId
          repositories { url purpose isActive }
          stack
          risks
        }
      }
    }
"""
PROJECT_WITHOUT_CONTEXT = """
    query ($pk: ID!) {
      private { project(pk: $pk) { techLeadId repositories { url purpose } } }
    }
"""
CONTRACT = """
    query ($pk: ID!) {
      private {
        contract(pk: $pk) {
          kind
          status
          startDate
          endDate
          actualHours
          adjustedHours
          slug
          scopingFolder
          changes { fromContractId toContractId date hours description }
          scope
          definitionOfDone
        }
      }
    }
"""


class TestProjectAndContractContext(ScopeTestCase):
    @classmethod
    @typing.override
    def setUpClass(cls):
        super().setUpClass()
        ur = dict(created_by=cls.user, modified_by=cls.user)
        cls.project = ProjectFactory.create(
            project_client=ClientFactory.create(slug="acme", **ur),
            contractor=ContractorFactory.create(**ur),
            slug="booking",
            tech_lead=cls.user,
            stack="Django, React",
            risks="One person knows the deploys",
            **ur,
        )
        ProjectRepository.objects.create(
            project=cls.project,
            url="https://github.com/org/old",
            purpose=ProjectRepository.Purpose.OTHER,
            is_active=False,
            **ur,
        )
        ProjectRepository.objects.create(
            project=cls.project,
            url="https://github.com/org/api",
            purpose=ProjectRepository.Purpose.BACKEND,
            **ur,
        )
        cls.contract = ContractFactory.create(
            project=cls.project,
            kind=Contract.Kind.FIXED_PRICE,
            status=Contract.Status.ACTIVE,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 6, 30),
            actual_hours=400,
            slug="app2026",
            scope="The booking flow",
            **ur,
        )
        ContractChange.objects.create(
            to_contract=cls.contract,
            date=datetime.date(2026, 3, 1),
            hours=40,
            description="Payment provider added",
            **ur,
        )

    def test_session_reads_the_fields(self):
        self.force_login(self.user)
        project = self.query_check(PROJECT, variables={"pk": self.gID(self.project.pk)})["data"]["private"]["project"]
        assert project["techLeadId"] == self.gID(self.user.pk)
        assert project["projectManagerId"] is None
        assert [r["url"] for r in project["repositories"]] == ["https://github.com/org/api", "https://github.com/org/old"]
        assert project["repositories"][0]["purpose"] == "BACKEND"
        assert (project["stack"], project["risks"]) == ("Django, React", "One person knows the deploys")
        contract = self.query_check(CONTRACT, variables={"pk": self.gID(self.contract.pk)})["data"]["private"]["contract"]
        assert (contract["kind"], contract["status"]) == ("FIXED_PRICE", "ACTIVE")
        assert (contract["startDate"], contract["endDate"]) == ("2026-01-01", "2026-06-30")
        assert (contract["actualHours"], contract["adjustedHours"]) == (400, 440)
        assert (contract["slug"], contract["scopingFolder"]) == ("app2026", "acme/booking/app2026")
        assert contract["changes"] == [
            {
                "fromContractId": None,
                "toContractId": self.gID(self.contract.pk),
                "date": "2026-03-01",
                "hours": 40,
                "description": "Payment provider added",
            },
        ]
        assert (contract["scope"], contract["definitionOfDone"]) == ("The booking flow", None)

    def test_internal_clients_are_flagged(self):
        query = "query ($pk: ID!) { private { client(pk: $pk) { isInternal } } }"
        client = self.project.project_client
        variables = {"pk": self.gID(client.pk)}
        content = self.token_query(query, [S.PROJECT_READ], variables)
        assert content["data"]["private"]["client"] == {"isInternal": False}
        client.is_internal = True
        client.save(update_fields=["is_internal"])
        content = self.token_query(query, [S.PROJECT_READ], variables)
        assert content["data"]["private"]["client"] == {"isInternal": True}

    def test_slack_channels_of_a_project_by_purpose(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        other = ProjectFactory.create(
            project_client=self.project.project_client,
            contractor=self.project.contractor,
            **ur,
        )
        purpose = ProjectSlackChannel.Purpose
        for project, channel_purpose, channel_id in (
            (self.project, purpose.DEPLOYMENT, "C0000000002"),
            (self.project, purpose.DISCUSSION, "C0000000001"),
            (other, purpose.DISCUSSION, "C0000000003"),
        ):
            ProjectSlackChannel.objects.create(project=project, purpose=channel_purpose, channel_id=channel_id, **ur)
        query = "query ($pk: ID!) { private { project(pk: $pk) { slackChannels { purpose channelId } } } }"
        content = self.token_query(query, [S.PROJECT_READ], {"pk": self.gID(self.project.pk)})
        assert content["data"]["private"]["project"]["slackChannels"] == [
            {"purpose": "DISCUSSION", "channelId": "C0000000001"},
            {"purpose": "DEPLOYMENT", "channelId": "C0000000002"},
        ]

    def test_catch_all_contracts_are_flagged(self):
        query = "query ($pk: ID!) { private { contract(pk: $pk) { isCatchAll } } }"
        variables = {"pk": self.gID(self.contract.pk)}
        content = self.token_query(query, [S.PROJECT_READ], variables)
        assert content["data"]["private"]["contract"] == {"isCatchAll": False}
        Contract.objects.filter(pk=self.contract.pk).update(is_catch_all=True)
        content = self.token_query(query, [S.PROJECT_READ], variables)
        assert content["data"]["private"]["contract"] == {"isCatchAll": True}

    def test_tokens_need_the_context_scope_for_context_text_only(self):
        variables = {"pk": self.gID(self.project.pk)}
        content = self.token_query(PROJECT_WITHOUT_CONTEXT, [S.PROJECT_READ], variables)
        assert "errors" not in content
        assert len(content["data"]["private"]["project"]["repositories"]) == 2
        assert "missing scope: context:read" in self.error_messages(self.token_query(PROJECT, [S.PROJECT_READ], variables))
        content = self.token_query(PROJECT, [S.PROJECT_READ, S.CONTEXT_READ], variables)
        assert "errors" not in content
        assert content["data"]["private"]["project"]["stack"] == "Django, React"


class TestValidation(ScopeTestCase):
    def test_contract_dates_in_order(self):
        contract = ContractFactory.build(
            project=self.task.contract.project,
            start_date=datetime.date(2026, 6, 1),
            end_date=datetime.date(2026, 5, 1),
        )
        with pytest.raises(ValidationError, match="end date"):
            contract.clean()

    def test_a_proposal_can_be_lost(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        contract = ContractFactory.create(
            project=self.task.contract.project,
            kind=Contract.Kind.INTERNAL,
            status=Contract.Status.LOST,
            **ur,
        )
        contract.full_clean()
        self.force_login(self.user)
        query = "query ($pk: ID!) { private { contract(pk: $pk) { status statusDisplay } } }"
        data = self.query_check(query, variables={"pk": self.gID(contract.pk)})["data"]["private"]["contract"]
        assert data == {"status": "LOST", "statusDisplay": "Lost"}

    def test_slugs_are_unique_within_their_parent(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        contractor = self.task.contract.project.contractor
        acme, other = (ClientFactory.create(slug=slug, **ur) for slug in ("acme", "other"))
        project = ProjectFactory.create(project_client=acme, contractor=contractor, slug="booking", **ur)
        same = ProjectFactory.create(project_client=other, contractor=contractor, slug="booking", **ur)
        ContractFactory.create(project=project, slug="app2026", **ur)
        ContractFactory.create(project=same, slug="app2026", **ur)
        for duplicate in (
            ClientFactory.build(slug="acme", **ur),
            ProjectFactory.build(project_client=acme, contractor=contractor, slug="booking", **ur),
            ContractFactory.build(project=project, slug="app2026", **ur),
        ):
            with pytest.raises(ValidationError, match="already exists"):
                duplicate.full_clean()

    def test_slugs_have_only_lower_case_letters_and_digits(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        for slug in ("app-2026", "App2026", "app 2026", "app/2026", "app2026\n"):
            with pytest.raises(ValidationError, match="lower case letters and digits"):
                ContractFactory.build(project=self.task.contract.project, slug=slug, **ur).full_clean()

    def test_the_longest_label_fits_github(self):
        slugs = [typing.cast("models.CharField", model._meta.get_field("slug")) for model in (Client, Project, Contract)]
        assert len("contract:--") + sum(slug.max_length or 0 for slug in slugs) <= 50

    def test_no_scoping_folder_until_all_three_slugs_are_set(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(slug="acme", **ur),
            contractor=self.task.contract.project.contractor,
            **ur,
        )
        contract = ContractFactory.create(project=project, slug="app2026", **ur)
        # slugs are optional: several records can have none
        ContractFactory.create(project=project, **ur)
        ContractFactory.create(project=project, **ur)
        query = "query ($pk: ID!) { private { contract(pk: $pk) { scopingFolder } } }"
        variables = {"pk": self.gID(contract.pk)}
        for slug, expected in ((None, None), ("booking", "acme/booking/app2026")):
            project.slug = slug
            project.save(update_fields=["slug"])
            content = self.token_query(query, [S.PROJECT_READ], variables)
            assert content["data"]["private"]["contract"] == {"scopingFolder": expected}

    def test_adjusted_hours(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        project = self.task.contract.project
        first, second = ContractFactory.create_batch(2, project=project, actual_hours=100, total_estimated_hours=90, **ur)
        no_hours, no_changes = ContractFactory.create_batch(2, project=project, total_estimated_hours=90, **ur)
        Contract.objects.filter(pk=no_changes.pk).update(actual_hours=0)
        for from_contract, to_contract, hours in (
            (first, second, 20.1),
            (first, no_hours, 10),
            (second, None, 5),
            (None, first, 0.2),
        ):
            ContractChange.objects.create(
                from_contract=from_contract,
                to_contract=to_contract,
                date=datetime.date(2026, 8, 15),
                hours=hours,
                description="Moved",
                **ur,
            )
        query = """
            query ($pk: ID!) {
              private {
                contract(pk: $pk) { actualHours adjustedHours totalEstimatedHours changes { hours } }
              }
            }
        """
        for contract, actual, adjusted, changes in (
            (first, 100, 70.1, [20.1, 10, 0.2]),
            (second, 100, 115.1, [20.1, 5]),
            # Hours can't be adjusted before the signed hours are known
            (no_hours, None, None, [10]),
            (no_changes, 0, 0, []),
        ):
            content = self.token_query(query, [S.PROJECT_READ], {"pk": self.gID(contract.pk)})
            assert content["data"]["private"]["contract"] == {
                "actualHours": actual,
                "adjustedHours": adjusted,
                "totalEstimatedHours": 90,
                "changes": [{"hours": hours} for hours in changes],
            }

    def test_total_hours_of_projects(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        project_kwargs = dict(
            project_client=self.task.contract.project.project_client,
            contractor=self.task.contract.project.contractor,
            **ur,
        )
        project, other, no_hours, empty = ProjectFactory.create_batch(4, **project_kwargs)
        first = ContractFactory.create(project=project, actual_hours=100, status=Contract.Status.ACTIVE, **ur)
        # Contracts without a status count too
        second = ContractFactory.create(project=project, actual_hours=200, **ur)
        ContractFactory.create(project=project, total_estimated_hours=50, **ur)
        for not_counted in (
            dict(is_archived=True),
            dict(is_catch_all=True),
            dict(status=Contract.Status.PROPOSED),
            dict(status=Contract.Status.LOST),
        ):
            ContractFactory.create(project=project, actual_hours=1000, **not_counted, **ur)
        elsewhere = ContractFactory.create(project=other, actual_hours=40, **ur)
        ContractFactory.create(project=no_hours, total_estimated_hours=50, **ur)
        for from_contract, to_contract, hours in ((first, second, 20), (first, elsewhere, 5), (None, second, 0.5)):
            ContractChange.objects.create(
                from_contract=from_contract,
                to_contract=to_contract,
                date=datetime.date(2026, 8, 15),
                hours=hours,
                description="Moved",
                **ur,
            )
        query = """
            query ($pk: ID!) {
              private { project(pk: $pk) { totalActualHours totalAdjustedHours contractsWithoutHours } }
            }
        """
        for expected_project, expected in (
            (project, (300, 295.5, 1)),
            (other, (40, 45, 0)),
            (no_hours, (None, None, 1)),
            (empty, (None, None, 0)),
        ):
            content = self.token_query(query, [S.PROJECT_READ], {"pk": self.gID(expected_project.pk)})
            assert tuple(content["data"]["private"]["project"].values()) == expected

    def test_total_hours_of_many_projects_take_the_same_queries(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        projects = ProjectFactory.create_batch(
            3,
            project_client=self.task.contract.project.project_client,
            contractor=self.task.contract.project.contractor,
            **ur,
        )
        for project in projects:
            ContractFactory.create_batch(2, project=project, actual_hours=10, **ur)
        with self.assertNumQueries(4):
            assert [hours.actual for hours in load_project_hours([project.pk for project in projects])] == [20, 20, 20]

    def test_hour_changes_need_two_different_contracts_and_positive_hours(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        contract = self.task.contract
        for values in (
            dict(from_contract=None, to_contract=None, hours=5),
            dict(from_contract=contract, to_contract=contract, hours=5),
            dict(from_contract=contract, to_contract=None, hours=0),
            dict(from_contract=None, to_contract=contract, hours=-5),
        ):
            change = ContractChange(date=datetime.date(2026, 8, 15), description="Moved", **values, **ur)
            with pytest.raises(ValidationError):
                change.full_clean()
            with pytest.raises(IntegrityError), transaction.atomic():
                change.save()

    def test_tasks_of_an_epic(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        task = TaskFactory.create(contract=self.task.contract, epic_code="E05", **ur)
        TaskFactory.create(contract=self.task.contract, epic_code="E06", **ur)
        content = self.token_query(
            'query { private { tasks(filters: {epicCode: {exact: "E05"}}) { items { id epicCode } } } }',
            [S.PROJECT_READ],
        )
        assert content["data"]["private"]["tasks"]["items"] == [{"id": self.gID(task.pk), "epicCode": "E05"}]

    def test_slack_channels_of_a_project(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        project = self.task.contract.project
        purpose = ProjectSlackChannel.Purpose
        ProjectSlackChannel.objects.create(project=project, purpose=purpose.DISCUSSION, channel_id="C0123456789", **ur)
        # One channel can have both purposes
        ProjectSlackChannel(project=project, purpose=purpose.DEPLOYMENT, channel_id="C0123456789", **ur).full_clean()
        with pytest.raises(ValidationError, match="already exists"):
            ProjectSlackChannel(project=project, purpose=purpose.DISCUSSION, channel_id="C9876543210", **ur).full_clean()
        for channel_id in ("#helix", "helix-deploy", "U0123456789", "c0123456789", "C0123456789\n"):
            with pytest.raises(ValidationError, match="channel ID"):
                ProjectSlackChannel(project=project, purpose=purpose.DEPLOYMENT, channel_id=channel_id, **ur).full_clean()

    def test_task_repository_of_the_same_project(self):
        ur = dict(created_by=self.user, modified_by=self.user)
        other = ProjectFactory.create(
            project_client=self.task.contract.project.project_client,
            contractor=self.task.contract.project.contractor,
            **ur,
        )
        repository = ProjectRepository.objects.create(project=other, url="https://github.com/org/x", **ur)
        task = TaskFactory.build(contract=self.task.contract, repository=repository)
        with pytest.raises(ValidationError, match="another project"):
            task.clean()
        own = ProjectRepository.objects.create(project=self.task.contract.project, url="https://github.com/org/y", **ur)
        TaskFactory.build(contract=self.task.contract, repository=own).clean()
