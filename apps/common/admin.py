import functools
import typing

from allauth.account.models import EmailAddress, EmailConfirmation
from allauth.socialaccount.models import SocialAccount, SocialApp, SocialToken
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.admin.utils import unquote
from django.contrib.admin.widgets import AdminTextInputWidget
from django.contrib.auth import get_permission_codename
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, router, transaction
from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from django.utils.html import format_html
from django.utils.translation import gettext
from djangoql.admin import DjangoQLSearchMixin as BaseDjangoQLSearchMixin
from djangoql.schema import DjangoQLSchema
from reversion.admin import VersionAdmin as OgVersionAdmin
from reversion.models import Revision, Version, VersionQuerySet

from apps.api_token.models import ApiToken
from apps.user.models import User

from .models import Event, UserResource
from .tasks import sync_rows_with_google_calendar

DjangoModel = typing.TypeVar("DjangoModel", bound=models.Model)


# -- Abstracts
class AdminDjangoQLSchema(DjangoQLSchema):
    """
    DjangoQL schema of the admin search. Leaves out API tokens, social login accounts, tokens and apps, email
    addresses and their confirmations, the admin log, and the version history (the log and the history hold copies
    of other models' data), so a search can't reach them through a relation. Also leaves out the context and the
    birthday of people, which the user admin shows only to some viewers. The base schema already leaves out `password`
    """

    exclude = (
        ApiToken,
        SocialAccount,
        SocialToken,
        SocialApp,
        EmailAddress,
        EmailConfirmation,
        LogEntry,
        Revision,
        Version,
    )
    # Model -> field names the search leaves out
    hidden_fields: typing.ClassVar[dict[type[models.Model], frozenset[str]]] = {
        ApiToken: frozenset({"hash"}),
        User: frozenset(User.PRIVATE_FIELDS),
    }

    @typing.override
    def get_fields(self, model):
        hidden = self.hidden_fields.get(model, frozenset())
        return [name for name in super().get_fields(model) if name not in hidden]


class DjangoQLSearchMixin(BaseDjangoQLSearchMixin):
    djangoql_schema = AdminDjangoQLSchema


class LockOnPostAdminMixin:
    """
    On a POST inside a transaction (the change and delete forms), locks the row before the admin reads it, so the form
    validates and saves the current row and holds the lock until the admin's transaction ends. A row deleted before
    the lock gives the admin's "doesn't exist" redirect, so a change form save never inserts it again. Values the editor
    posts overwrite the current ones
    """

    model: type[models.Model]

    def get_object(self, request: HttpRequest, object_id: str, from_field: str | None = None):
        using = router.db_for_write(self.model)
        if request.method == "POST" and transaction.get_connection(using).in_atomic_block:
            opts = self.model._meta
            field = typing.cast("models.Field", opts.pk if from_field is None else opts.get_field(from_field))
            try:
                value = field.to_python(object_id)
            except (ValidationError, ValueError):
                return None
            list(
                self.model._base_manager.using(using)
                .select_for_update()
                .filter(**{field.name: value})
                .values_list("pk", flat=True),
            )
        return super().get_object(request, object_id, from_field)  # type: ignore[reportAttributeAccessIssue]


class VersionAdmin(LockOnPostAdminMixin, OgVersionAdmin):
    """
    Revert and recover act only on versions of this admin's model. Reverting a revision restores every object
    in it, so a non-superuser needs the permission for every model in the revision
    """

    history_latest_first = True

    @staticmethod
    def _versions() -> VersionQuerySet:
        return typing.cast("VersionQuerySet", Version.objects.all())

    def _check_revision_permission(self, request: HttpRequest, version: Version, action: str):
        user = typing.cast("User", request.user)
        if user.is_superuser:
            return
        content_type_ids = version.revision.version_set.values_list("content_type", flat=True)
        for content_type in ContentType.objects.filter(pk__in=content_type_ids):
            model = content_type.model_class()
            if model is None:
                raise PermissionDenied
            perm = f"{model._meta.app_label}.{get_permission_codename(action, model._meta)}"
            if not user.has_perm(perm):
                raise PermissionDenied

    @typing.override
    def recover_view(self, request, version_id, extra_context=None):
        version = get_object_or_404(self._versions().get_for_model(self.model), pk=version_id)
        self._check_revision_permission(request, version, "add")
        return super().recover_view(request, version_id, extra_context)

    @typing.override
    def revision_view(self, request, object_id, version_id, extra_context=None):
        version = get_object_or_404(
            self._versions().get_for_object_reference(self.model, unquote(object_id)),
            pk=version_id,
        )
        self._check_revision_permission(request, version, "change")
        return super().revision_view(request, object_id, version_id, extra_context)


class ClientIdWidget(AdminTextInputWidget):
    """
    Text input with a button that fills it with a new ULID
    """

    class Media:
        css = {"all": ("css/admin-client-id.css",)}
        js = ("js/admin-client-id.js",)

    @typing.override
    def render(self, name, value, attrs=None, renderer=None):
        html = super().render(name, value, attrs, renderer)
        return format_html(
            '<span class="client-id-widget">{}'
            '<button type="button" class="button" data-generate-ulid-for="{}">{}</button></span>',
            html,
            (attrs or {}).get("id", ""),
            gettext("Generate ULID"),
        )


class ClientIdAdminMixin:
    """
    Shows client_id with a button that generates a ULID, read only once the record exists
    """

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "client_id":
            kwargs["widget"] = ClientIdWidget
        return super().formfield_for_dbfield(db_field, request, **kwargs)  # type: ignore[reportAttributeAccessIssue]

    def get_readonly_fields(self, request: HttpRequest, obj=None) -> list[str]:
        readonly_fields = list(super().get_readonly_fields(request, obj))  # type: ignore[reportAttributeAccessIssue]
        if obj is None:
            return readonly_fields
        # Clients match their records by client id, so it stays fixed once the record exists
        return [*readonly_fields, "client_id"]


class ReadOnlyAdminMixin:
    """
    View permission only: nobody, superusers included, can add, change or delete
    """

    def has_add_permission(self, *_, **__):
        return False

    def has_change_permission(self, *_, **__):
        return False

    def has_delete_permission(self, *_, **__):
        return False


class PreventDeleteAdminMixin:
    def has_delete_permission(self, request, obj=None):
        return False


class UserResourceAdmin(DjangoQLSearchMixin, admin.ModelAdmin):
    @typing.override
    def get_list_display(self, request):
        list_display = super().get_list_display(request)
        for field in ["created_by", "modified_by"]:
            if field not in list_display:
                list_display = [
                    *list_display,
                    field,
                ]
        return list_display

    @typing.override
    def get_readonly_fields(self, *args, **kwargs):
        readonly_fields = super().get_readonly_fields(*args, **kwargs)  # type: ignore[reportAttributeAccessIssue]
        return [
            # To maintain order
            *dict.fromkeys(
                [
                    *readonly_fields,
                    "created_at",
                    "created_by",
                    "modified_at",
                    "modified_by",
                ],
            ),
        ]

    @typing.override
    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        obj.modified_by = request.user
        super().save_model(request, obj, form, change)  # type: ignore[reportAttributeAccessIssue]

    @typing.override
    def save_formset(self, request, form, formset, change) -> None:
        if not issubclass(formset.model, UserResource):
            return super().save_formset(request, form, formset, change)
        # https://docs.djangoproject.com/en/4.2/ref/contrib/admin/#django.contrib.admin.ModelAdmin.save_formset
        instances = formset.save(commit=False)
        for obj in formset.deleted_objects:
            obj.delete()
        for instance in instances:
            # UserResource changes
            if instance.pk is None:
                instance.created_by = request.user
            instance.modified_by = request.user
            instance.save()
        return None

    @typing.override
    def get_queryset(self, request: HttpRequest) -> models.QuerySet[DjangoModel]:
        return super().get_queryset(request).select_related("created_by", "modified_by")


class UserResourceTabularInline(admin.TabularInline):
    @typing.override
    def get_readonly_fields(self, *args, **kwargs):
        readonly_fields = super().get_readonly_fields(*args, **kwargs)  # type: ignore[reportAttributeAccessIssue]
        return [
            # To maintain order
            *dict.fromkeys(
                [
                    *readonly_fields,
                    "created_at",
                    "created_by",
                    "modified_at",
                    "modified_by",
                ],
            ),
        ]


# -- Common Models
@admin.action(description="Sync with google calendar", permissions=["change"])
def sync_with_google_calendar(modeladmin, request, queryset):
    to_process_qs = queryset.exclude(google_calendar_sync_status=Event.GoogleCalendarSyncStatus.SUCCESS)
    pks = list(to_process_qs.values_list("pk", flat=True))
    transaction.on_commit(functools.partial(sync_rows_with_google_calendar, Event, pks))


@admin.register(Event)
class EventAdmin(ClientIdAdminMixin, VersionAdmin, UserResourceAdmin):
    search_fields = ("name",)
    list_display = ("name", "type", "start_date", "end_date")
    list_filter = ("type", "google_calendar_sync_status")
    ordering = ("start_date",)
    exclude = ("google_calendar_html_link",)
    actions = [sync_with_google_calendar]

    @typing.override
    def get_readonly_fields(self, *args, **kwargs):
        readonly_fields = super().get_readonly_fields(*args, **kwargs)  # type: ignore[reportAttributeAccessIssue]
        return [
            # To maintain order
            *dict.fromkeys(
                [
                    *readonly_fields,
                    "google_calendar_sync_status",
                    "google_calendar_event_id",
                    "google_calendar_html_link_anchor",
                ],
            ),
        ]

    @admin.display(description="Google calendar")
    def google_calendar_html_link_anchor(self, obj):
        if obj.google_calendar_html_link:
            return format_html(
                '<a href="{0}" target="_blank">{0}</a>',
                obj.google_calendar_html_link,
            )
        return "-"

    @typing.override
    def save_model(self, request, obj, form, change):
        obj.google_calendar_sync_status = Event.GoogleCalendarSyncStatus.PENDING
        super().save_model(request, obj, form, change)
        # FIXME(thenav56): Make this async with celery
        transaction.on_commit(functools.partial(sync_rows_with_google_calendar, Event, [obj.pk]))
