import datetime
import typing
from unittest import mock

from apps.api_token.scopes import ApiTokenScope
from apps.project.factories import ClientFactory, ProjectFactory
from apps.project.models import Deadline, Project
from apps.track.change_batches.project import project_handler
from apps.track.models import ChangeBatch
from apps.track.tests.test_change_batches import BATCH_RESULT, ChangeBatchTestCase, user_with_perms
from apps.user.factories import UserFactory, group_member
from apps.user.groups import PROJECT_MANAGER

PLAN_PROJECT = f"""
    mutation ($data: ProjectBatchPlanInput!) {{
      private {{
        planProjectBatch(data: $data) {{ {BATCH_RESULT} }}
      }}
    }}
"""


class TestProjectBatch(ChangeBatchTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.manager = group_member(PROJECT_MANAGER)
        self.force_login(self.manager)

    def plan(self, **values) -> dict:
        items = [{"update": {"id": self.gID(self.project.pk), **values}}]
        return self.run_mutation(PLAN_PROJECT, "planProjectBatch", self.plan_data(items))

    def test_update(self):
        lead, client = UserFactory.create(), ClientFactory.create(**self.ur_kwargs)
        before = project_handler.snapshot(self.project)
        changes = {
            "name": "Booking",
            "shortName": "BK",
            "slug": "booking",
            "description": "Booking app",
            "projectClient": self.gID(client.pk),
            "techLead": self.gID(lead.pk),
            "projectManager": self.gID(self.manager.pk),
            "stack": "Django, React",
            "docsUrl": "https://example.com/docs",
            "conventions": "Trunk based",
            "clientRoles": "Product owner",
            "risks": "One person knows the deploys",
            "notes": "Weekly calls",
        }
        assert changes.keys() == before.keys()
        batch = self.planned(self.plan(**changes))
        assert batch.kind == ChangeBatch.Kind.PROJECT
        assert (batch.items.get().before, batch.items.get().after) == (before, changes)
        self.project.refresh_from_db()
        assert project_handler.snapshot(self.project) == before

        assert self.apply(batch.pk)["ok"] is True
        self.project.refresh_from_db()
        assert project_handler.snapshot(self.project) == changes
        assert (self.project.created_by, self.project.modified_by) == (self.owner, self.manager)

    def test_clearing_values(self):
        Project.objects.filter(pk=self.project.pk).update(slug="booking", tech_lead=self.manager, stack="Django")
        batch = self.planned(self.plan(slug=None, techLead=None, stack=""))
        assert self.apply(batch.pk)["ok"] is True
        self.project.refresh_from_db()
        assert (self.project.slug, self.project.tech_lead, self.project.stack) == (None, None, "")

    def test_errors(self):
        ProjectFactory.create(
            project_client=self.project.project_client,
            contractor=self.project.contractor,
            slug="booking",
            **self.ur_kwargs,
        )
        for field, value in (
            ("slug", "booking"),
            ("slug", "with-hyphen"),
            ("slug", ""),
            ("name", ""),
            ("projectClient", "999999"),
            ("techLead", "999999"),
            ("docsUrl", "not a url"),
        ):
            response = self.plan(**{field: value})
            assert [(error["index"], error["field"]) for error in response["errors"]] == [(0, field)], (field, value)
        assert not ChangeBatch.objects.exists()

    def test_slug_taken_after_planning(self):
        batch = self.planned(self.plan(slug="booking"))
        ProjectFactory.create(
            project_client=self.project.project_client,
            contractor=self.project.contractor,
            slug="booking",
            **self.ur_kwargs,
        )
        response = self.apply(batch.pk)
        assert [error["messages"] for error in response["errors"]] == [["Another project of the client has this slug."]]
        assert response["result"]["state"] == "FAILED"

    def test_two_projects_with_the_same_slug(self):
        items = [{"update": {"id": self.gID(project.pk), "slug": "new"}} for project in (self.project, self.project_2)]
        response = self.run_mutation(PLAN_PROJECT, "planProjectBatch", self.plan_data(items))
        assert self.errors(response) == [(1, "slug", ["Another project of the client has this slug."])]

    @mock.patch("apps.track.change_batches.google_calendar.publish_google_calendar_task")
    def test_short_name_syncs_the_open_deadlines(self, publish):
        status = Deadline.GoogleCalendarSyncStatus
        dates = {"start_date": datetime.date(2027, 1, 4), "end_date": datetime.date(2027, 1, 29)}
        for project, is_archived in ((self.project, False), (self.project, True), (self.project_2, False)):
            Deadline.objects.create(
                name="Beta",
                project=project,
                is_archived=is_archived,
                google_calendar_sync_status=status.SUCCESS,
                **dates,
                **self.ur_kwargs,
            )
        for values, expected in (({"name": "Booking"}, []), ({"shortName": "BK"}, [(self.project.pk, False)])):
            batch = self.planned(self.plan(**values))
            with self.captureOnCommitCallbacks(execute=True):
                assert self.apply(batch.pk)["ok"] is True
            pending = Deadline.objects.filter(google_calendar_sync_status=status.PENDING)
            assert list(pending.values_list("project_id", "is_archived")) == expected
            assert publish.call_count == len(expected)

    def test_other_managers_and_tokens_without_the_scope(self):
        variables = self.plan_data([{"update": {"id": self.gID(self.project.pk), "name": "Booking"}}])
        contract_manager = user_with_perms("manage_contracts")
        content = self.token_request(PLAN_PROJECT, [ApiTokenScope.PROJECT_WRITE], variables, user=contract_manager)
        assert content["errors"][0]["message"] == "Only users who can manage projects can access this"
        content = self.token_request(PLAN_PROJECT, [ApiTokenScope.CONTRACT_WRITE], variables, user=self.manager)
        assert content["errors"][0]["message"] == "missing scope: project:write"
        content = self.token_request(PLAN_PROJECT, [ApiTokenScope.PROJECT_WRITE], variables, user=self.manager)
        assert content["data"]["private"]["planProjectBatch"]["ok"] is True
