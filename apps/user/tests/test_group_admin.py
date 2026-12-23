import typing

from django.urls import reverse

from apps.user.factories import UserFactory, group_member
from apps.user.groups import PROJECT_MANAGER, QUOTE_MANAGER
from main.tests import TestCase

# Admin pages the group needs, by URL name
PROJECT_MANAGER_PAGES = [
    *(
        f"admin:{model}_{page}"
        for model in (
            "project_client",
            "project_contractor",
            "project_deadline",
            "project_project",
            "track_contract",
            "track_task",
            "common_event",
            "track_timeentry",
        )
        for page in ("changelist", "add")
    ),
    "admin:track_changebatch_changelist",
    "admin:user_user_changelist",
    "admin:journal_journal_changelist",
    "admin:journal_journalavailabilityhistory_changelist",
    "admin:standup_quote_changelist",
    "admin:standup_standupgatheraroundmedia_changelist",
    "admin:standup_dailyuserstandup_changelist",
]

QUOTE_MANAGER_PAGES = [
    "admin:standup_quote_changelist",
    "admin:standup_quote_add",
    "admin:standup_standupgatheraroundmedia_changelist",
    "admin:standup_standupgatheraroundmedia_add",
    "admin:track_changebatch_changelist",
]

# Admin pages only superusers open
SUPERUSER_PAGES = [
    "admin:auth_group_changelist",
    "admin:api_token_apitoken_changelist",
    "admin:slack_availability_slackavailabilitythread_changelist",
    "admin:slack_availability_slackavailabilityrun_changelist",
    "admin:account_emailaddress_changelist",
    "admin:socialaccount_socialaccount_changelist",
    "admin:socialaccount_socialapp_changelist",
    "admin:socialaccount_socialtoken_changelist",
    "admin:user_user_add",
    "admin:track_changebatch_add",
    "admin:journal_journalavailabilityhistory_add",
]

PROJECT_MANAGER_BLOCKED = [
    *SUPERUSER_PAGES,
    "admin:journal_journal_add",
    "admin:standup_quote_add",
    "admin:standup_standupgatheraroundmedia_add",
    "admin:standup_dailyuserstandup_add",
]

QUOTE_MANAGER_BLOCKED = [
    *SUPERUSER_PAGES,
    *(page for page in PROJECT_MANAGER_PAGES if page not in QUOTE_MANAGER_PAGES),
]


class TestGroupAdminPages(TestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.project_manager = group_member(PROJECT_MANAGER)
        cls.quote_manager = group_member(QUOTE_MANAGER)

    def statuses(self, user, pages: list[str]) -> dict[str, int]:
        self.client.force_login(user)
        return {page: self.client.get(reverse(page)).status_code for page in pages}

    def test_project_manager(self):
        assert self.statuses(self.project_manager, PROJECT_MANAGER_PAGES) == dict.fromkeys(PROJECT_MANAGER_PAGES, 200)
        assert self.statuses(self.project_manager, PROJECT_MANAGER_BLOCKED) == dict.fromkeys(
            PROJECT_MANAGER_BLOCKED,
            403,
        )

    def test_quote_manager(self):
        assert self.statuses(self.quote_manager, QUOTE_MANAGER_PAGES) == dict.fromkeys(QUOTE_MANAGER_PAGES, 200)
        assert self.statuses(self.quote_manager, QUOTE_MANAGER_BLOCKED) == dict.fromkeys(QUOTE_MANAGER_BLOCKED, 403)

    def test_member_of_both_groups(self):
        user = group_member(PROJECT_MANAGER, QUOTE_MANAGER)
        pages = [*PROJECT_MANAGER_PAGES, *QUOTE_MANAGER_PAGES]
        assert self.statuses(user, pages) == dict.fromkeys(pages, 200)
        assert self.statuses(user, SUPERUSER_PAGES) == dict.fromkeys(SUPERUSER_PAGES, 403)

    def test_superuser_opens_every_page(self):
        superuser = UserFactory.create(is_staff=True, is_superuser=True)
        pages = [*PROJECT_MANAGER_PAGES, *QUOTE_MANAGER_PAGES, "admin:user_user_add", "admin:auth_group_changelist"]
        assert self.statuses(superuser, pages) == dict.fromkeys(pages, 200)
