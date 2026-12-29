import datetime
import io
import typing

import pytz
from django.core.management import call_command
from django.utils import timezone

from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import TimeEntry
from apps.user.factories import UserFactory
from main.tests import TestCase


class TestFixEmploymentDates(TestCase):
    JOINED = pytz.utc.localize(datetime.datetime(2024, 2, 5, 6))

    @classmethod
    @typing.override
    def setUpClass(cls):
        super().setUpClass()
        # Logged before joining
        cls.early = UserFactory.create(date_joined=cls.JOINED)
        # Left without a leaving date
        cls.leaver = UserFactory.create(date_joined=cls.JOINED, is_active=False)
        # Left with a leaving date
        cls.left = UserFactory.create(date_joined=cls.JOINED, is_active=False, left_on=datetime.date(2024, 2, 20))
        # Last logged before joining
        cls.rejoined = UserFactory.create(
            date_joined=cls.JOINED,
            is_active=False,
            joined_on=datetime.date(2025, 3, 4),
        )
        ur_kwargs = dict(created_by=cls.early, modified_by=cls.early)
        project = ProjectFactory.create(
            project_client=ClientFactory.create(**ur_kwargs),
            contractor=ContractorFactory.create(**ur_kwargs),
            **ur_kwargs,
        )
        task = TaskFactory.create(contract=ContractFactory.create(project=project, **ur_kwargs), **ur_kwargs)
        for user, date, status in [
            (cls.early, "2024-02-01", TimeEntry.Status.DONE),
            (cls.early, "2024-02-06", TimeEntry.Status.DONE),
            # Not logged
            (cls.early, "2024-01-20", TimeEntry.Status.TODO),
            (cls.leaver, "2024-02-09", TimeEntry.Status.DONE),
            (cls.leaver, "2024-02-12", TimeEntry.Status.TODO),
            (cls.left, "2024-02-09", TimeEntry.Status.DONE),
            (cls.rejoined, "2024-02-09", TimeEntry.Status.DONE),
        ]:
            TimeEntryFactory.create(user=user, task=task, date=date, status=status, duration=60)

    def _get_dates(self, user):
        user.refresh_from_db()
        return user.date_joined, user.left_on

    def test_dry_run(self):
        call_command("fix_employment_dates", stdout=io.StringIO())
        assert self._get_dates(self.early) == (self.JOINED, None)
        assert self._get_dates(self.leaver) == (self.JOINED, None)

    def test_apply(self):
        call_command("fix_employment_dates", "--apply", stdout=io.StringIO())
        joined, left_on = self._get_dates(self.early)
        assert (timezone.localdate(joined), left_on) == (datetime.date(2024, 2, 1), None)
        assert self._get_dates(self.leaver) == (self.JOINED, datetime.date(2024, 2, 9))
        assert self._get_dates(self.left) == (self.JOINED, datetime.date(2024, 2, 20))
        assert self._get_dates(self.rejoined) == (self.JOINED, None)
