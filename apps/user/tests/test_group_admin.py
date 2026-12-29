import datetime
import typing
from unittest import mock

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken
from django import forms
from django.contrib import admin
from django.contrib.admin.widgets import RelatedFieldWidgetWrapper
from django.contrib.auth import get_permission_codename
from django.contrib.auth.models import Group
from django.db import models
from django.urls import reverse

from apps.api_token.factories import ApiTokenFactory
from apps.common import tasks as common_tasks
from apps.common.factories import EventFactory
from apps.journal.factories import JournalFactory
from apps.journal.models import Journal, JournalAvailabilityHistory
from apps.project.factories import ClientFactory, ContractorFactory, ProjectFactory
from apps.project.models import Deadline, Project, ProjectRepository
from apps.slack_availability.factories import SlackAvailabilityRunFactory, SlackAvailabilityThreadFactory
from apps.standup.factories import DailyUserStandupFactory, QuoteFactory, StandupGatherAroundMediaFactory
from apps.track.factories import ContractFactory, TaskFactory, TimeEntryFactory
from apps.track.models import ChangeBatch, ChangeBatchItem, Contract
from apps.user.factories import UserFactory, group_member
from apps.user.groups import GROUPS, HR, PROJECT_MANAGER, QUOTE_MANAGER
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
            "project_projectrepository",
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

    def test_hr_member_without_staff_status_cannot_log_in(self):
        user = UserFactory.create(password="hr-password")
        user.groups.add(Group.objects.get(name=HR))
        response = self.client.post(
            reverse("admin:login"),
            {"username": user.email, "password": "hr-password", "next": reverse("admin:index")},
        )
        assert response.status_code == 200
        assert response.context["form"].errors
        self.client.force_login(user)
        response = self.client.get(reverse("admin:index"))
        assert response.status_code == 302
        assert response["Location"].startswith(reverse("admin:login"))

    def test_superuser_opens_every_page(self):
        superuser = UserFactory.create(is_staff=True, is_superuser=True)
        pages = [*PROJECT_MANAGER_PAGES, *QUOTE_MANAGER_PAGES, "admin:user_user_add", "admin:auth_group_changelist"]
        assert self.statuses(superuser, pages) == dict.fromkeys(pages, 200)


# Admin page -> permission actions of which any opens it
PAGE_ACTIONS = {
    "changelist": ("view", "change"),
    "add": ("add",),
    "change": ("view", "change"),
    "history": ("view", "change"),
    "delete": ("delete",),
}

# Admins whose change form the group saves
PROJECT_MANAGER_EDITABLE = [
    "common.event",
    "user.user",
    "project.client",
    "project.contractor",
    "project.deadline",
    "project.project",
    "project.projectrepository",
    "track.contract",
    "track.task",
    "track.timeentry",
]
QUOTE_MANAGER_EDITABLE = ["standup.quote", "standup.standupgatheraroundmedia"]


def granted(groups: tuple[str, ...], model: type[models.Model], actions: tuple[str, ...]) -> bool:
    perms = {perm for group in groups for perm in GROUPS[group]}
    opts = model._meta
    return any(f"{opts.app_label}.{get_permission_codename(action, opts)}" in perms for action in actions)


def url_name(model: type[models.Model], page: str) -> str:
    return f"admin:{model._meta.app_label}_{model._meta.model_name}_{page}"


def form_data(form: forms.BaseForm) -> dict[str, typing.Any]:
    """
    POST data of the form's current values, as a browser sends it. Leaves out disabled and file fields
    """
    data: dict[str, typing.Any] = {}
    for name, field in form.fields.items():
        if field.disabled or isinstance(field, forms.FileField):
            continue
        bound = form[name]
        value = bound.value()
        widget = field.widget.widget if isinstance(field.widget, RelatedFieldWidgetWrapper) else field.widget
        if isinstance(widget, forms.MultiWidget):
            values = value if isinstance(value, list | tuple) else widget.decompress(value) or []
            suffixes: list[str] = widget.widgets_names  # type: ignore[reportAttributeAccessIssue]
            for suffix, subwidget, subvalue in zip(suffixes, widget.widgets, values, strict=True):
                data[f"{bound.html_name}{suffix}"] = subwidget.format_value(subvalue) or ""
        elif isinstance(widget, forms.CheckboxInput):
            if value:
                data[bound.html_name] = "on"
        elif isinstance(widget, forms.SelectMultiple):
            data[bound.html_name] = widget.format_value(value)
        elif isinstance(widget, forms.Select):
            data[bound.html_name] = next(iter(widget.format_value(value)), "")
        else:
            data[bound.html_name] = widget.format_value(value) or ""
    return data


def change_form_data(response) -> dict[str, typing.Any]:
    """
    POST data that saves a rendered admin change form unchanged, with the existing rows of its inlines
    """
    data = form_data(response.context["adminform"].form)
    for inline in response.context["inline_admin_formsets"]:
        formset = inline.formset
        management = formset.management_form
        data.update({management.add_prefix(name): management[name].value() for name in management.fields})
        data[management.add_prefix("TOTAL_FORMS")] = len(formset.initial_forms)
        for form in formset.initial_forms:
            data.update(form_data(form))
    return data


class TestEveryAdminPageForGroupMembers(TestCase):
    """
    Each group member opens exactly the admin pages its permissions cover, and saves change forms unchanged
    """

    objects: typing.ClassVar[dict[type[models.Model], models.Model]]

    @classmethod
    @typing.override
    def setUpTestData(cls):
        user = UserFactory.create()
        resource = {"created_by": user, "modified_by": user}
        project = ProjectFactory.create(
            short_name="PRJ",
            project_client=ClientFactory.create(**resource),
            contractor=ContractorFactory.create(**resource),
            **resource,
        )
        contract = ContractFactory.create(project=project, **resource)
        task = TaskFactory.create(contract=contract, **resource)
        TaskFactory.create(contract=contract, **resource)
        quote = QuoteFactory.create(**resource)
        media = StandupGatherAroundMediaFactory.create(**resource)
        journal = JournalFactory.create(user=user, date=datetime.date(2024, 1, 1), leave_type=Journal.LeaveType.FULL)
        batch = ChangeBatch.objects.create(
            kind=ChangeBatch.Kind.QUOTE,
            actor=user,
            auth_method=ChangeBatch.AuthMethod.SESSION,
            reason="Quotes",
        )
        ChangeBatchItem.objects.create(
            batch=batch,
            index=0,
            kind=ChangeBatch.Kind.QUOTE,
            action=ChangeBatchItem.Action.UPDATE,
            target_id=quote.pk,
            user=user,
        )
        thread = SlackAvailabilityThreadFactory.create(user=user)
        social_app = SocialApp.objects.create(provider="google", name="Google", client_id="client", secret="secret")
        social_account = SocialAccount.objects.create(user=user, provider="google", uid="uid")
        cls.objects = {
            obj._meta.model: obj
            for obj in (
                user,
                project,
                project.project_client,
                project.contractor,
                contract,
                task,
                TimeEntryFactory.create(user=user, task=task, date=datetime.date(2024, 1, 10)),
                Deadline.objects.create(
                    name="Deadline",
                    project=project,
                    contract=contract,
                    start_date=datetime.date(2024, 1, 1),
                    end_date=datetime.date(2024, 2, 1),
                    **resource,
                ),
                EventFactory.create(start_date=datetime.date(2024, 1, 1), end_date=datetime.date(2024, 1, 2), **resource),
                ProjectRepository.objects.create(project=project, url="https://github.com/org/api", **resource),
                quote,
                media,
                DailyUserStandupFactory.create(
                    date=datetime.date(2024, 1, 1),
                    quote=quote,
                    gather_around_media=media,
                    conductor=user,
                ),
                journal,
                JournalAvailabilityHistory.record(
                    journal,
                    leave_type_before=None,
                    wfh_type_before=None,
                    source=JournalAvailabilityHistory.Source.ADMIN,
                    changed_by=user,
                ),
                batch,
                thread,
                SlackAvailabilityRunFactory.create(thread=thread, today=datetime.date(2024, 1, 1)),
                ApiTokenFactory.create(user=user),
                Group.objects.get(name=PROJECT_MANAGER),
                EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True),
                social_app,
                social_account,
                SocialToken.objects.create(app=social_app, account=social_account, token="token"),
            )
            if obj is not None
        }

    def test_every_admin_has_an_object(self):
        assert set(admin.site._registry) - set(self.objects) == set()

    def page_statuses(self, groups: tuple[str, ...]) -> tuple[dict[str, int], dict[str, int]]:
        """
        Status of every admin page for a member of the groups, and the status its permissions give
        """
        self.client.force_login(group_member(*groups))
        actual, expected = {}, {}
        for model in admin.site._registry:
            pk = self.objects[model].pk
            for page, actions in PAGE_ACTIONS.items():
                key = f"{model._meta.label_lower} {page}"
                args = [] if page in ("changelist", "add") else [pk]
                actual[key] = self.client.get(reverse(url_name(model, page), args=args)).status_code
                expected[key] = 200 if granted(groups, model, actions) else 403
        return actual, expected

    def saved_change_forms(self, groups: tuple[str, ...]) -> dict[str, typing.Any]:
        """
        Result of saving the change form of each editable admin unchanged: the redirect status, or the form errors
        """
        self.client.force_login(group_member(*groups))
        results = {}
        for model in admin.site._registry:
            if not granted(groups, model, ("change",)):
                continue
            url = reverse(url_name(model, "change"), args=[self.objects[model].pk])
            with mock.patch.object(common_tasks, "GoogleCalendar"):
                response = self.client.post(url, change_form_data(self.client.get(url)))
            if response.status_code == 200:
                results[model._meta.label_lower] = [
                    response.context["adminform"].form.errors,
                    *(inline.formset.errors for inline in response.context["inline_admin_formsets"]),
                ]
            else:
                results[model._meta.label_lower] = response.status_code
        return results

    def test_project_manager_pages(self):
        actual, expected = self.page_statuses((PROJECT_MANAGER,))
        assert actual == expected

    def test_quote_manager_pages(self):
        actual, expected = self.page_statuses((QUOTE_MANAGER,))
        assert actual == expected

    def test_hr_pages(self):
        actual, expected = self.page_statuses((HR,))
        # The history page redirects before its permission check when the object is outside the user's rows, and HR
        # manages no kind of change batch
        expected["track.changebatch history"] = 302
        assert actual == expected
        assert 200 not in actual.values()

    def test_member_of_both_groups_pages(self):
        actual, expected = self.page_statuses((PROJECT_MANAGER, QUOTE_MANAGER))
        assert actual == expected

    def test_project_manager_saves_change_forms(self):
        saved = self.saved_change_forms((PROJECT_MANAGER,))
        assert saved == dict.fromkeys(PROJECT_MANAGER_EDITABLE, 302)

    def test_quote_manager_saves_change_forms(self):
        saved = self.saved_change_forms((QUOTE_MANAGER,))
        assert saved == dict.fromkeys(QUOTE_MANAGER_EDITABLE, 302)

    def test_member_of_both_groups_saves_change_forms(self):
        saved = self.saved_change_forms((PROJECT_MANAGER, QUOTE_MANAGER))
        assert saved == dict.fromkeys([*PROJECT_MANAGER_EDITABLE, *QUOTE_MANAGER_EDITABLE], 302)

    def test_project_manager_edits_the_inlines_of_projects_and_contracts(self):
        self.client.force_login(group_member(PROJECT_MANAGER))
        for model, prefixes in (
            (Project, {"repositories", "slack_channels"}),
            (Contract, {"hours_moved_in", "hours_moved_out", "tasks"}),
        ):
            response = self.client.get(reverse(url_name(model, "change"), args=[self.objects[model].pk]))
            formsets = [inline.formset for inline in response.context["inline_admin_formsets"]]
            assert {formset.prefix for formset in formsets} == prefixes
            assert all(inline.has_change_permission for inline in response.context["inline_admin_formsets"])

    def test_contract_form_saves_its_tasks(self):
        self.client.force_login(group_member(PROJECT_MANAGER))
        url = reverse(url_name(Contract, "change"), args=[self.objects[Contract].pk])
        data = change_form_data(self.client.get(url))
        assert data["tasks-INITIAL_FORMS"] == 2

        response = self.client.post(url, data)

        assert response.status_code == 302
