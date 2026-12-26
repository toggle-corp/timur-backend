import datetime
import typing

import pytest
from django.core.exceptions import ValidationError

from apps.api_token.scopes import ApiTokenScope
from apps.api_token.tests.test_scopes import ScopeTestCase
from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.project.models import ProjectRepository
from apps.track.factories import ContractFactory, TaskFactory
from apps.track.models import Contract, ContractChange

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
          contractedHours
          changes { date hours reason }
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
            project_client=ClientFactory.create(**ur),
            contractor=ContractorFactory.create(**ur),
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
            contracted_hours=400,
            scope="The booking flow",
            **ur,
        )
        ContractChange.objects.create(
            contract=cls.contract,
            date=datetime.date(2026, 3, 1),
            hours=40,
            reason="Payment provider added",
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
        assert (contract["startDate"], contract["endDate"], contract["contractedHours"]) == ("2026-01-01", "2026-06-30", 400)
        assert contract["changes"] == [{"date": "2026-03-01", "hours": 40, "reason": "Payment provider added"}]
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
