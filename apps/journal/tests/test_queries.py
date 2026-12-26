import typing

from django.contrib.auth.models import Permission

from apps.journal.models import Journal
from apps.user.factories import UserFactory
from main.tests import TestCase

Leave = Journal.LeaveType
Wfh = Journal.WorkFromHomeType


class TestUserAvailabilitiesQuery(TestCase):
    """
    `userAvailabilities` lists every user's leave and work-from-home days, for superusers and users who can manage
    all time entries.
    """

    QUERY = """
        query ($dateGte: Date!, $dateLte: Date!, $users: [ID!], $leaveOnly: Boolean! = false) {
          private {
            userAvailabilities(dateGte: $dateGte, dateLte: $dateLte, users: $users, leaveOnly: $leaveOnly) {
              userId
              date
              leaveType
              wfhType
              user {
                id
              }
            }
          }
        }
    """

    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.user = UserFactory.create()
        cls.superuser = UserFactory.create(is_superuser=True)
        cls.manager = UserFactory.create()
        cls.manager.user_permissions.add(Permission.objects.get(codename="manage_all_time_entries"))
        cls.user_2 = UserFactory.create()
        for user, date, leave_type, wfh_type in (
            (cls.user, "2024-01-01", Leave.FULL, None),
            (cls.user_2, "2024-01-01", None, Wfh.FULL),
            (cls.user, "2024-01-02", Leave.FIRST_HALF, Wfh.SECOND_HALF),
            (cls.user_2, "2024-01-03", Leave.SECOND_HALF, None),
            # Journal text only: no row
            (cls.user, "2024-01-04", None, None),
            # Outside the range
            (cls.user, "2023-12-31", Leave.FULL, None),
        ):
            Journal.objects.create(
                user=user,
                date=date,
                leave_type=leave_type,
                wfh_type=wfh_type,
                journal_text="Private notes",
            )

    @typing.override
    def setUp(self):
        super().setUp()
        self.force_login(self.manager)

    def _availabilities(self, assert_errors: bool = False, **variables) -> typing.Any:
        content = self.query_check(
            self.QUERY,
            variables={"dateGte": "2024-01-01", "dateLte": "2024-01-31", **variables},
            assert_errors=assert_errors,
        )
        if assert_errors:
            return content
        return content["data"]["private"]["userAvailabilities"]

    def _row(self, user, date: str, leave: str | None, wfh: str | None) -> dict:
        return {"userId": self.gID(user.pk), "date": date, "leaveType": leave, "wfhType": wfh, "user": {"id": str(user.pk)}}

    def test_denied_for_other_users(self):
        self.force_login(self.user)
        content = self._availabilities(assert_errors=True)
        assert content["data"] is None
        assert [error["message"] for error in content["errors"]] == [
            "Only users who can view or manage all time entries can access this",
        ]

    def test_allowed_for_superusers_and_managers(self):
        for user in (self.superuser, self.manager):
            self.force_login(user)
            assert len(self._availabilities()) == 4

    def test_leave_and_wfh_days(self):
        # Ordered by date, then user. Half-day leave and WFH are returned as is.
        assert self._availabilities() == [
            self._row(self.user, "2024-01-01", "FULL", None),
            self._row(self.user_2, "2024-01-01", None, "FULL"),
            self._row(self.user, "2024-01-02", "FIRST_HALF", "SECOND_HALF"),
            self._row(self.user_2, "2024-01-03", "SECOND_HALF", None),
        ]

    def test_filters(self):
        assert self._availabilities(users=[self.gID(self.user_2.pk)]) == [
            self._row(self.user_2, "2024-01-01", None, "FULL"),
            self._row(self.user_2, "2024-01-03", "SECOND_HALF", None),
        ]
        assert [(row["userId"], row["date"]) for row in self._availabilities(leaveOnly=True)] == [
            (self.gID(self.user.pk), "2024-01-01"),
            (self.gID(self.user.pk), "2024-01-02"),
            (self.gID(self.user_2.pk), "2024-01-03"),
        ]
        assert self._availabilities(users=[]) == []

    def test_no_journal_text(self):
        content = self.query_check(
            'query { private { userAvailabilities(dateGte: "2024-01-01", dateLte: "2024-01-31") { journalText } } }',
            assert_errors=True,
        )
        assert "Cannot query field 'journalText'" in content["errors"][0]["message"]

    def test_date_range_limit(self):
        assert len(self._availabilities(dateGte="2023-12-31", dateLte="2024-12-30")) == 5
        content = self._availabilities(dateGte="2023-12-31", dateLte="2024-12-31", assert_errors=True)
        assert content["data"] is None
        assert [(error["message"], error["extensions"]) for error in content["errors"]] == [
            ("Date range can be at most 366 days.", {"code": "limit_exceeded", "limit": "date_range"}),
        ]
