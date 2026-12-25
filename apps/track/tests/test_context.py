import typing

from apps.api_token.scopes import ApiTokenScope
from apps.api_token.tests.test_scopes import ScopeTestCase
from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.project.models import ProjectRepository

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

    def test_session_reads_the_fields(self):
        self.force_login(self.user)
        project = self.query_check(PROJECT, variables={"pk": self.gID(self.project.pk)})["data"]["private"]["project"]
        assert project["techLeadId"] == self.gID(self.user.pk)
        assert project["projectManagerId"] is None
        assert [r["url"] for r in project["repositories"]] == ["https://github.com/org/api", "https://github.com/org/old"]
        assert project["repositories"][0]["purpose"] == "BACKEND"
        assert (project["stack"], project["risks"]) == ("Django, React", "One person knows the deploys")

    def test_tokens_need_the_context_scope_for_context_text_only(self):
        variables = {"pk": self.gID(self.project.pk)}
        content = self.token_query(PROJECT_WITHOUT_CONTEXT, [S.PROJECT_READ], variables)
        assert "errors" not in content
        assert len(content["data"]["private"]["project"]["repositories"]) == 2
        assert "missing scope: context:read" in self.error_messages(self.token_query(PROJECT, [S.PROJECT_READ], variables))
        content = self.token_query(PROJECT, [S.PROJECT_READ, S.CONTEXT_READ], variables)
        assert "errors" not in content
        assert content["data"]["private"]["project"]["stack"] == "Django, React"
