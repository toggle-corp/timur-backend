import typing

from django import forms
from django.contrib import admin
from django.contrib.admin.utils import flatten_fieldsets
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.contrib.auth.forms import UserChangeForm
from django.core.exceptions import PermissionDenied
from django.db import models
from django.http import HttpRequest
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.common.admin import DjangoQLSearchMixin

from .models import User


class HasSlackUserIdFilter(admin.SimpleListFilter):
    title = _("Slack User ID")
    parameter_name = "has_slack_user_id"

    @typing.override
    def lookups(self, request, model_admin):
        return (
            ("yes", gettext("Has value")),
            ("no", gettext("Is empty")),
        )

    @typing.override
    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.exclude(slack_user_id__isnull=True).exclude(slack_user_id__exact="")
        if self.value() == "no":
            return queryset.filter(slack_user_id__isnull=True) | queryset.filter(slack_user_id__exact="")
        return queryset


# Fields a staff user who isn't a superuser can change, given `user.change_user`
NON_SUPERUSER_EDITABLE_FIELDS: tuple[str, ...] = (
    "first_name",
    "last_name",
    "department",
    "assign_for_standup",
    "exclude_from_slides",
)


def is_superuser(request: HttpRequest) -> bool:
    return getattr(request.user, "is_superuser", False)


def can_change_is_active(editor: typing.Any, target: models.Model | None) -> bool:
    """
    Whether a non-superuser editor can change `is_active` of the stored target user.
    Never on themselves or on a superuser. An inactive target can be reactivated only when it isn't staff
    """
    if target is None or target.pk == getattr(editor, "pk", None):
        return False
    if getattr(target, "is_superuser", False):
        return False
    return getattr(target, "is_active", False) or not getattr(target, "is_staff", False)


def non_superuser_editable_fields(editor: typing.Any, target: models.Model | None) -> set[str]:
    """
    Fields of the stored target user a non-superuser editor can change
    """
    fields = set(NON_SUPERUSER_EDITABLE_FIELDS)
    if can_change_is_active(editor, target):
        fields.add("is_active")
    return fields


class LimitedUserChangeForm(UserChangeForm):
    """
    Change form of non-superusers. Rejects a change to any field outside the editable ones
    """

    editable_fields: typing.ClassVar[set[str]] = set()

    @typing.override
    def clean(self):
        cleaned_data = super().clean()
        if blocked := sorted(set(self.changed_data) - self.editable_fields):
            raise forms.ValidationError(
                gettext("You can't change these fields: %(fields)s"),
                params={"fields": ", ".join(blocked)},
            )
        return cleaned_data


@admin.register(User)
class UserAdmin(DjangoQLSearchMixin, DjangoUserAdmin):
    list_display = (
        "email",
        "is_active",
        "first_name",
        "last_name",
        "department",
        "joined_on",
        "left_on",
        "is_staff",
        "assign_for_standup",
        "exclude_from_slides",
    )
    list_filter = (
        "is_staff",
        "is_superuser",
        "is_active",
        "groups",
        "assign_for_standup",
        "exclude_from_slides",
        HasSlackUserIdFilter,
    )
    search_fields = ("first_name", "last_name", "email")
    ordering = ("email",)

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "email",
                    "password",
                ),
            },
        ),
        (
            _("Personal info"),
            {
                "fields": (
                    "first_name",
                    "last_name",
                    "department",
                    "display_picture",
                    "slack_user_id",
                    "github_username",
                ),
            },
        ),
        (_("Employment"), {"fields": ("is_active", "joined_on", "left_on", "birthday")}),
        (
            _("Standup"),
            {
                "fields": (
                    "assign_for_standup",
                    "exclude_from_slides",
                ),
            },
        ),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                ),
            },
        ),
        (_("Important dates"), {"fields": ("last_login", "date_joined")}),
        (
            _("Context"),
            {
                "description": _(
                    "Visible to the person, to people with the permission to view other users' context, and to"
                    " their agents.",
                ),
                "fields": User.CONTEXT_FIELDS,
            },
        ),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("email", "password1", "password2"),
            },
        ),
    )

    @typing.override
    def get_fieldsets(self, request: HttpRequest, obj=None) -> typing.Any:
        """
        Leaves out the context and the birthday of people whose context the viewer can't see
        """
        fieldsets = super().get_fieldsets(request, obj)
        if obj is None or typing.cast("User", obj).context_visible_to(request.user):
            return fieldsets
        visible = [
            (name, {**options, "fields": tuple(field for field in options["fields"] if field not in User.PRIVATE_FIELDS)})
            for name, options in fieldsets
        ]
        return [(name, options) for name, options in visible if options["fields"]]

    @typing.override
    def get_readonly_fields(self, request: HttpRequest, obj=None):
        readonly_fields = super().get_readonly_fields(request, obj)
        if is_superuser(request):
            return readonly_fields
        editable = non_superuser_editable_fields(request.user, obj)
        fields = [field for field in flatten_fieldsets(self.get_fieldsets(request, obj)) if isinstance(field, str)]
        return [*dict.fromkeys([*readonly_fields, *(field for field in fields if field not in editable)])]

    @typing.override
    def get_form(self, request: HttpRequest, obj=None, change=False, **kwargs):
        if not is_superuser(request) and obj is not None:
            kwargs["form"] = type(
                "LimitedUserChangeForm",
                (LimitedUserChangeForm,),
                {"editable_fields": non_superuser_editable_fields(request.user, obj)},
            )
        return super().get_form(request, obj, change=change, **kwargs)

    @typing.override
    def save_model(self, request: HttpRequest, obj, form, change: bool):
        if change and not is_superuser(request):
            stored = User.objects.get(pk=obj.pk)
            editable = non_superuser_editable_fields(request.user, stored)
            if changed := [
                field.attname
                for field in User._meta.fields
                if field.attname not in editable and getattr(stored, field.attname) != getattr(obj, field.attname)
            ]:
                raise PermissionDenied(f"Only superusers can change: {', '.join(changed)}")
        super().save_model(request, obj, form, change)

    @typing.override
    def has_add_permission(self, request: HttpRequest):
        return is_superuser(request) and super().has_add_permission(request)

    @typing.override
    def has_delete_permission(self, request: HttpRequest, obj=None):
        return is_superuser(request) and super().has_delete_permission(request, obj)

    @typing.override
    def user_change_password(self, request: HttpRequest, id, form_url=""):  # noqa: A002
        # Django opens the password form to anyone with `change_user`
        if not is_superuser(request):
            raise PermissionDenied
        return super().user_change_password(request, id, form_url)
