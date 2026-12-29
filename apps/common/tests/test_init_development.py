import io
import json

from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import override_settings

from apps.user.factories import UserFactory
from apps.user.groups import GROUPS, PROJECT_MANAGER
from apps.user.models import User
from main.tests import TestCase


def project(name: str, project_manager_email: str) -> dict:
    return {
        "name": name,
        "project_manager_email": project_manager_email,
        "client": "Client",
        "contractor": "Contractor",
        "contracts": [{"name": "Support", "hours": 10, "tasks": [{"name": "Review", "hours": 2}]}],
    }


@override_settings(DEBUG=True, ALLOW_DUMMY_DATA_SCRIPT=True)
class TestInitDevelopment(TestCase):
    def test_project_managers_are_staff_in_the_group(self):
        existing_pm = UserFactory.create(email="existing-pm@xyz.com")
        superuser_pm = UserFactory.create(email="superuser-pm@xyz.com", is_staff=True, is_superuser=True)
        Group.objects.filter(name=PROJECT_MANAGER).delete()
        data = {
            "projects": [
                project("Alpha", "new-pm@xyz.com"),
                project("Beta", existing_pm.email),
                project("Gamma", superuser_pm.email),
            ],
            "user_emails": ["dev@xyz.com"],
        }
        call_command("init_development", input_file=io.StringIO(json.dumps(data)), stdout=io.StringIO())

        group = Group.objects.get(name=PROJECT_MANAGER)
        assert group.permissions.count() == len(GROUPS[PROJECT_MANAGER])
        for email in ("new-pm@xyz.com", existing_pm.email):
            user = User.objects.get(email=email)
            assert (user.is_staff, user.is_superuser) == (True, False), email
            assert list(user.groups.all()) == [group], email
        superuser_pm.refresh_from_db()
        assert (superuser_pm.is_staff, superuser_pm.is_superuser) == (True, True)
        assert not superuser_pm.groups.exists()
        developer = User.objects.get(email="dev@xyz.com")
        assert (developer.is_staff, developer.is_superuser) == (False, False)
        assert not developer.groups.exists()
