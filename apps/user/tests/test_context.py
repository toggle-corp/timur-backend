import datetime
import typing

import pytest
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError

from apps.api_token.scopes import ApiTokenScope
from apps.api_token.tests.test_scopes import ScopeTestCase
from apps.user.factories import UserFactory

S = ApiTokenScope

USER = """
    query ($pk: ID!) {
      private {
        users(filters: { id: { exact: $pk } }) {
          items { isActive joinedOn leftOn birthday context { skills focusAreas } }
        }
      }
    }
"""
ME = "query { public { me { context { skills growingInto } } } }"


class TestPeopleContext(ScopeTestCase):
    @classmethod
    @typing.override
    def setUpClass(cls):
        super().setUpClass()
        cls.person = UserFactory.create(skills="Django, PostGIS", focus_areas="Helix")
        cls.leaver = UserFactory.create(
            is_active=False,
            joined_on=datetime.date(2024, 2, 1),
            left_on=datetime.date(2026, 10, 31),
            birthday=datetime.date(1995, 3, 9),
        )
        cls.manager = UserFactory.create()
        cls.manager.user_permissions.add(Permission.objects.get(codename="view_user_context"))

    def person_as(self, viewer, person=None) -> dict:
        self.force_login(viewer)
        pk = (person or self.person).pk
        items = self.query_check(USER, variables={"pk": pk})["data"]["private"]["users"]["items"]
        assert len(items) == 1
        return items[0]

    def test_only_the_person_and_people_with_the_permission_see_it(self):
        expected = {
            "isActive": True,
            "joinedOn": None,
            "leftOn": None,
            "birthday": None,
            "context": {"skills": "Django, PostGIS", "focusAreas": "Helix"},
        }
        assert self.person_as(self.manager) == expected
        assert self.person_as(self.person) == expected
        assert self.person_as(self.user) == {**expected, "context": None}

    def test_people_who_left(self):
        leaver = self.person_as(self.user, self.leaver)
        assert (leaver["isActive"], leaver["joinedOn"], leaver["leftOn"]) == (False, "2024-02-01", "2026-10-31")

    def test_slack_ids_of_people(self):
        query = "query ($pk: ID!) { private { users(filters: { id: { exact: $pk } }) { items { slackUserId } } } }"
        for person, expected in (
            (UserFactory.create(slack_user_id="U0123ABCD"), "U0123ABCD"),
            (UserFactory.create(slack_user_id=""), None),
        ):
            content = self.token_query(query, [S.USER_READ], {"pk": person.pk})
            assert content["data"]["private"]["users"]["items"] == [{"slackUserId": expected}]

    def test_github_usernames(self):
        person = UserFactory.create(github_username="Asha-Rai")
        query = "query ($pk: ID!) { private { users(filters: { id: { exact: $pk } }) { items { githubUsername } } } }"
        content = self.token_query(query, [S.USER_READ], {"pk": person.pk})
        assert content["data"]["private"]["users"]["items"] == [{"githubUsername": "asha-rai"}]
        for value in ("@asha", "https://github.com/asha", "asha-"):
            person.github_username = value
            with pytest.raises(ValidationError, match="username only"):
                person.clean_fields()
        other = UserFactory.create()
        other.github_username = "ASHA-RAI"
        with pytest.raises(ValidationError, match="already exists"):
            other.full_clean(exclude=["password"])
        # Empty values don't count as duplicates
        assert [UserFactory.create(github_username="").github_username for _ in range(2)] == [None, None]

    def test_birthdays_show_no_year(self):
        assert self.person_as(self.user, self.leaver)["birthday"] == "03-09"

    def test_leaving_date_is_not_before_the_joining_date(self):
        self.leaver.left_on = datetime.date(2024, 1, 31)
        with pytest.raises(ValidationError, match="before the joining date"):
            self.leaver.clean()

    def test_me_shows_my_own_context(self):
        self.force_login(self.person)
        me = self.query_check(ME)["data"]["public"]["me"]
        assert me == {"context": {"skills": "Django, PostGIS", "growingInto": None}}

    def test_tokens_need_the_people_context_scope(self):
        self.user.user_permissions.add(Permission.objects.get(codename="view_user_context"))
        variables = {"pk": self.person.pk}
        content = self.token_query(USER, [S.USER_READ], variables)
        assert "missing scope: people_context:read" in self.error_messages(content)
        content = self.token_query(USER, [S.USER_READ, S.PEOPLE_CONTEXT_READ], variables)
        assert "errors" not in content
        assert content["data"]["private"]["users"]["items"][0]["context"]["skills"] == "Django, PostGIS"
