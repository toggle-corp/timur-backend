import datetime
import typing

import pytest
from django.contrib import admin
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory
from django.urls import reverse

from apps.user.admin import LimitedUserChangeForm, non_superuser_editable_fields
from apps.user.factories import UserFactory, group_member
from apps.user.groups import PROJECT_MANAGER, QUOTE_MANAGER
from apps.user.models import User
from main.tests import TestCase

EDITABLE = {"first_name", "last_name", "department", "assign_for_standup", "exclude_from_slides", "is_active"}


def change_data(user: User, **kwargs) -> dict:
    """
    POST data of the user change form with the user's current values
    """
    data = {
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "department": user.department or "",
        "display_picture": user.display_picture or "",
        "slack_user_id": user.slack_user_id or "",
        "last_login_0": "",
        "last_login_1": "",
        "date_joined_0": user.date_joined.strftime("%Y-%m-%d"),
        "date_joined_1": user.date_joined.strftime("%H:%M:%S"),
        "groups": [str(pk) for pk in user.groups.values_list("pk", flat=True)],
        "user_permissions": [str(pk) for pk in user.user_permissions.values_list("pk", flat=True)],
    }
    for flag in ("assign_for_standup", "exclude_from_slides", "is_active", "is_staff", "is_superuser"):
        if getattr(user, flag):
            data[flag] = "on"
    for key, value in kwargs.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    return data


class UserAdminTestCase(TestCase):
    @classmethod
    @typing.override
    def setUpTestData(cls):
        cls.project_manager = group_member(PROJECT_MANAGER)
        cls.superuser = UserFactory.create(is_staff=True, is_superuser=True)
        cls.target = UserFactory.create(department=User.Department.DEVELOPMENT, slack_user_id="U1")
        cls.superuser_target = UserFactory.create(is_staff=True, is_superuser=True)
        cls.staff_target = UserFactory.create(is_staff=True)
        cls.inactive_target = UserFactory.create(is_active=False)
        cls.inactive_staff_target = UserFactory.create(is_active=False, is_staff=True)

    @staticmethod
    def change_url(user: User) -> str:
        return reverse("admin:user_user_change", args=[user.pk])

    @staticmethod
    def password_url(user: User) -> str:
        return reverse("admin:auth_user_password_change", args=[user.pk])

    def post_change(self, user: User, **kwargs):
        return self.client.post(self.change_url(user), change_data(user, **kwargs))

    def assert_is_active(self, user: User, posted: bool, expected: bool | None = None, **kwargs):
        """
        POST `is_active=posted` for the user and check the stored value is `expected` (default: `posted`)
        """
        response = self.post_change(user, is_active="on" if posted else None, **kwargs)
        assert response.status_code == 302, response.content
        user.refresh_from_db()
        assert user.is_active is (posted if expected is None else expected)


class TestUserAdminForProjectManagers(UserAdminTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.client.force_login(self.project_manager)

    def editable_fields(self, user: User) -> set[str]:
        response = self.client.get(self.change_url(user))
        assert response.status_code == 200
        return set(response.context["adminform"].form.fields) - {"password"}

    def test_editable_fields(self):
        assert self.editable_fields(self.target) == EDITABLE
        assert self.editable_fields(self.superuser_target) == EDITABLE - {"is_active"}
        assert self.editable_fields(self.project_manager) == EDITABLE - {"is_active"}
        assert self.editable_fields(self.staff_target) == EDITABLE
        assert self.editable_fields(self.inactive_target) == EDITABLE
        assert self.editable_fields(self.inactive_staff_target) == EDITABLE - {"is_active"}

    def test_changes_allowed_fields(self):
        response = self.post_change(
            self.target,
            first_name="Ada",
            last_name="Lovelace",
            department=str(User.Department.QUALITY_ASSURANCE),
            assign_for_standup=None,
            exclude_from_slides="on",
        )
        assert response.status_code == 302, response.content
        self.target.refresh_from_db()
        assert (self.target.first_name, self.target.last_name) == ("Ada", "Lovelace")
        assert self.target.department == User.Department.QUALITY_ASSURANCE
        assert (self.target.assign_for_standup, self.target.exclude_from_slides) == (False, True)

    def test_deactivates_a_user_who_is_not_a_superuser(self):
        response = self.post_change(self.target, is_active=None)
        assert response.status_code == 302, response.content
        self.target.refresh_from_db()
        assert self.target.is_active is False

    def test_deactivates_a_staff_user_who_is_not_a_superuser(self):
        self.assert_is_active(self.staff_target, False)

    def test_reactivates_an_inactive_user_who_is_not_staff(self):
        self.assert_is_active(self.inactive_target, True)

    def test_cannot_reactivate_an_inactive_staff_user(self):
        self.assert_is_active(self.inactive_staff_target, True, expected=False, first_name="Changed")
        assert self.inactive_staff_target.first_name == "Changed"
        form_class = type(
            "Form",
            (LimitedUserChangeForm,),
            {"editable_fields": non_superuser_editable_fields(self.project_manager, self.inactive_staff_target)},
        )
        form = form_class(change_data(self.inactive_staff_target, is_active="on"), instance=self.inactive_staff_target)
        assert not form.is_valid()
        assert "is_active" in form.non_field_errors()[0]

    def test_cannot_deactivate_themselves(self):
        self.assert_is_active(self.project_manager, False, expected=True, first_name="Changed")
        assert self.project_manager.first_name == "Changed"
        form_class = type(
            "Form",
            (LimitedUserChangeForm,),
            {"editable_fields": non_superuser_editable_fields(self.project_manager, self.project_manager)},
        )
        form = form_class(change_data(self.project_manager, is_active=None), instance=self.project_manager)
        assert not form.is_valid()
        assert "is_active" in form.non_field_errors()[0]

    def test_cannot_deactivate_a_superuser(self):
        response = self.post_change(self.superuser_target, is_active=None, first_name="Changed")
        assert response.status_code == 302, response.content
        self.superuser_target.refresh_from_db()
        assert self.superuser_target.is_active is True
        assert self.superuser_target.first_name == "Changed"

    def test_hand_built_post_cannot_change_other_fields(self):
        group = Group.objects.get(name=QUOTE_MANAGER)
        permission = Permission.objects.get(codename="delete_user")
        before = User.objects.get(pk=self.target.pk)
        response = self.post_change(
            self.target,
            email="new@xyz.com",
            slack_user_id="U2",
            display_picture="https://example.com/picture.png",
            is_staff="on",
            is_superuser="on",
            groups=[str(group.pk)],
            user_permissions=[str(permission.pk)],
            password="pbkdf2_sha256$1$salt$hash",
            last_login_0="2026-01-01",
            last_login_1="10:00:00",
            date_joined_0="2020-01-01",
            date_joined_1="10:00:00",
        )
        assert response.status_code == 302, response.content
        after = User.objects.get(pk=self.target.pk)
        for field in User._meta.fields:
            assert getattr(after, field.attname) == getattr(before, field.attname), field.attname
        assert not after.groups.exists()
        assert not after.user_permissions.exists()

    def test_cannot_change_own_flags_or_groups(self):
        response = self.post_change(self.project_manager, is_superuser="on", groups=[], user_permissions=[])
        assert response.status_code == 302, response.content
        self.project_manager.refresh_from_db()
        assert self.project_manager.is_superuser is False
        assert list(self.project_manager.groups.values_list("name", flat=True)) == [PROJECT_MANAGER]

    def test_password_add_and_delete_are_blocked(self):
        old_password = self.target.password
        assert self.client.get(self.password_url(self.target)).status_code == 403
        response = self.client.post(
            self.password_url(self.superuser_target),
            {"password1": "a-new-Password-9", "password2": "a-new-Password-9"},
        )
        assert response.status_code == 403
        self.target.refresh_from_db()
        assert self.target.password == old_password
        assert self.client.get(reverse("admin:user_user_add")).status_code == 403
        assert self.client.post(reverse("admin:user_user_add"), {}).status_code == 403
        delete_url = reverse("admin:user_user_delete", args=[self.target.pk])
        assert self.client.get(delete_url).status_code == 403
        assert self.client.post(delete_url, {"post": "yes"}).status_code == 403
        assert User.objects.filter(pk=self.target.pk).exists()
        response = self.client.get(reverse("admin:user_user_changelist"))
        assert response.status_code == 200
        # The only user action is delete_selected
        assert response.context["action_form"] is None

    def test_form_rejects_protected_changes(self):
        form_class = type("Form", (LimitedUserChangeForm,), {"editable_fields": {"first_name"}})
        data = change_data(self.target, email="new@xyz.com", first_name="Ada")
        form = form_class(data, instance=self.target)
        assert not form.is_valid()
        assert "email" in form.non_field_errors()[0]

    def test_save_model_rejects_protected_changes(self):
        request = RequestFactory().post("/")
        request.user = self.project_manager
        model_admin = admin.site._registry[User]
        target = User.objects.get(pk=self.superuser_target.pk)
        target.is_active = False
        with pytest.raises(PermissionDenied, match="is_active"):
            model_admin.save_model(request, target, None, change=True)
        for user, is_active in ((self.project_manager, False), (self.inactive_staff_target, True)):
            target = User.objects.get(pk=user.pk)
            target.is_active = is_active
            with pytest.raises(PermissionDenied, match="is_active"):
                model_admin.save_model(request, target, None, change=True)
            assert User.objects.get(pk=user.pk).is_active is not is_active
        target = User.objects.get(pk=self.target.pk)
        target.is_superuser = True
        with pytest.raises(PermissionDenied, match="is_superuser"):
            model_admin.save_model(request, target, None, change=True)
        assert User.objects.get(pk=self.target.pk).is_superuser is False


class TestUserAdminForSuperusers(UserAdminTestCase):
    @typing.override
    def setUp(self):
        super().setUp()
        self.client.force_login(self.superuser)

    def test_no_read_only_fields(self):
        response = self.client.get(self.change_url(self.superuser_target))
        assert response.status_code == 200
        assert response.context["adminform"].readonly_fields == ()

    def test_changes_every_field(self):
        group = Group.objects.get(name=QUOTE_MANAGER)
        permission = Permission.objects.get(codename="delete_user")
        response = self.post_change(
            self.superuser_target,
            email="changed@xyz.com",
            first_name="Grace",
            slack_user_id="U9",
            display_picture="https://example.com/picture.png",
            is_active=None,
            is_staff=None,
            is_superuser=None,
            groups=[str(group.pk)],
            user_permissions=[str(permission.pk)],
        )
        assert response.status_code == 302, response.content
        user = User.objects.get(pk=self.superuser_target.pk)
        assert (user.email, user.first_name, user.slack_user_id) == ("changed@xyz.com", "Grace", "U9")
        assert user.display_picture == "https://example.com/picture.png"
        assert (user.is_active, user.is_staff, user.is_superuser) == (False, False, False)
        assert list(user.groups.all()) == [group]
        assert list(user.user_permissions.all()) == [permission]

    def test_changes_is_active_of_anyone(self):
        self.assert_is_active(self.target, False)
        self.assert_is_active(self.staff_target, False)
        self.assert_is_active(self.inactive_target, True)
        self.assert_is_active(self.inactive_staff_target, True)
        self.assert_is_active(self.superuser_target, False)
        self.assert_is_active(self.superuser, False)

    def test_changes_passwords(self):
        response = self.client.post(
            self.password_url(self.superuser_target),
            {"password1": "a-new-Password-9", "password2": "a-new-Password-9"},
        )
        assert response.status_code == 302, response.content
        self.superuser_target.refresh_from_db()
        assert self.superuser_target.check_password("a-new-Password-9")

    def test_adds_and_deletes_users(self):
        response = self.client.post(
            reverse("admin:user_user_add"),
            {"email": "added@xyz.com", "password1": "a-new-Password-9", "password2": "a-new-Password-9"},
        )
        assert response.status_code == 302, response.content
        added = User.objects.get(email="added@xyz.com")
        response = self.client.post(reverse("admin:user_user_delete", args=[added.pk]), {"post": "yes"})
        assert response.status_code == 302, response.content
        assert not User.objects.filter(pk=added.pk).exists()


class TestPrivateFields(UserAdminTestCase):
    """
    The context and the birthday of a person, for the person and for users with `view_user_context`
    """

    @typing.override
    def setUp(self):
        super().setUp()
        self.person = UserFactory.create(notes="Plans a sabbatical", birthday=datetime.date(1987, 3, 9))

    def page(self, viewer: User, person: User) -> str:
        self.client.force_login(viewer)
        response = self.client.get(reverse("admin:user_user_change", args=[person.pk]))
        assert response.status_code == 200
        return response.content.decode()

    def test_change_page(self):
        manager = self.project_manager
        hidden = self.page(manager, self.person)
        assert "Plans a sabbatical" not in hidden
        assert "1987" not in hidden
        assert self.person.email in hidden

        manager.user_permissions.add(Permission.objects.get(codename="view_user_context"))
        User.objects.filter(pk=self.project_manager.pk).update(notes="My own notes")
        for viewer in (User.objects.get(pk=manager.pk), self.superuser):
            shown = self.page(viewer, self.person)
            assert "Plans a sabbatical" in shown
            assert "1987" in shown
        manager.user_permissions.clear()
        assert "My own notes" in self.page(User.objects.get(pk=manager.pk), manager)

    def test_change_with_dates_in_the_wrong_order(self):
        """
        A form that shows the dates read only reports them without a field
        """
        dates = {"joined_on": datetime.date(2025, 3, 4), "left_on": datetime.date(2024, 2, 1)}
        User.objects.filter(pk=self.person.pk).update(**dates)
        self.person.refresh_from_db()
        self.client.force_login(self.project_manager)
        url = reverse("admin:user_user_change", args=[self.person.pk])
        response = self.client.post(url, change_data(self.person, first_name="Asha"))
        assert response.status_code == 200
        errors = response.context["adminform"].form.non_field_errors()
        assert errors == ["The leaving date can't be before the joining date."]
