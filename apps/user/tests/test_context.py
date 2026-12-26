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
          items { isActive joinedOn leftOn birthday skills focusAreas }
        }
      }
    }
"""
ME = "query { public { me { skills growingInto } } }"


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
            "skills": "Django, PostGIS",
            "focusAreas": "Helix",
        }
        assert self.person_as(self.manager) == expected
        assert self.person_as(self.person) == expected
        assert self.person_as(self.user) == {**expected, "skills": None, "focusAreas": None}

    def test_people_who_left(self):
        leaver = self.person_as(self.user, self.leaver)
        assert (leaver["isActive"], leaver["joinedOn"], leaver["leftOn"]) == (False, "2024-02-01", "2026-10-31")

    def test_birthdays_show_no_year(self):
        assert self.person_as(self.user, self.leaver)["birthday"] == "03-09"

    def test_leaving_date_is_not_before_the_joining_date(self):
        self.leaver.left_on = datetime.date(2024, 1, 31)
        with pytest.raises(ValidationError, match="before the joining date"):
            self.leaver.clean()

    def test_me_shows_my_own_context(self):
        self.force_login(self.person)
        assert self.query_check(ME)["data"]["public"]["me"] == {"skills": "Django, PostGIS", "growingInto": None}

    def test_tokens_need_the_people_context_scope(self):
        self.user.user_permissions.add(Permission.objects.get(codename="view_user_context"))
        variables = {"pk": self.person.pk}
        content = self.token_query(USER, [S.USER_READ], variables)
        assert "missing scope: people_context:read" in self.error_messages(content)
        content = self.token_query(USER, [S.USER_READ, S.PEOPLE_CONTEXT_READ], variables)
        assert "errors" not in content
        assert content["data"]["private"]["users"]["items"][0]["skills"] == "Django, PostGIS"
