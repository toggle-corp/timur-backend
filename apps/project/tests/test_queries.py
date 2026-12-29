import typing

from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.user.factories import UserFactory
from main.tests import TestCase


class TestProjectsQuery(TestCase):
    QUERY = "query ($filters: ProjectFilter) { private { projects(filters: $filters) { items { id } } } }"

    @classmethod
    @typing.override
    def setUpClass(cls):
        super().setUpClass()
        cls.user = UserFactory.create()
        ur_kwargs = dict(created_by=cls.user, modified_by=cls.user)
        cls.clients = [ClientFactory.create(**ur_kwargs) for _ in range(2)]
        cls.contractors = [ContractorFactory.create(**ur_kwargs) for _ in range(2)]
        cls.projects = [
            ProjectFactory.create(project_client=client, contractor=contractor, **ur_kwargs)
            for client, contractor in zip(cls.clients, cls.contractors, strict=True)
        ]

    def test_filters_on_related_objects(self):
        self.force_login(self.user)
        for filters in (
            {"projectClient": {"pk": self.gID(self.clients[1].pk)}},
            {"contractor": {"pk": self.gID(self.contractors[1].pk)}},
        ):
            content = self.query_check(self.QUERY, variables={"filters": filters})
            items = content["data"]["private"]["projects"]["items"]
            assert items == [{"id": self.gID(self.projects[1].pk)}], filters
